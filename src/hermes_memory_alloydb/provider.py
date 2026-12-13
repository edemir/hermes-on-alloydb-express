"""Hermes Agent MemoryProvider implementation backed by AlloyDB Express (PG 18)."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import AlloyDBConfig, is_dsn_configured
from .db import AlloyDBPool
from .ledger import AlloyDBLedger
from .media import UploaderFn
from .sql_guard import ReadOnlySQLViolation

logger = logging.getLogger(__name__)


def _ensure_package_logging() -> None:
    """Attach a dedicated INFO stderr handler so `[alloydb-*]` logs appear even when Hermes sets root=WARNING."""
    pkg_logger = logging.getLogger("hermes_memory_alloydb")
    pkg_logger.setLevel(logging.INFO)
    if not any(getattr(h, "_hermes_alloydb_handler", False) for h in pkg_logger.handlers):
        handler = logging.StreamHandler(sys.__stderr__ or sys.stderr)
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("[hermes-alloydb] %(levelname)s %(message)s"))
        setattr(handler, "_hermes_alloydb_handler", True)
        pkg_logger.addHandler(handler)
    pkg_logger.propagate = False


# Gracefully inherit Hermes's MemoryProvider ABC when running inside Hermes Agent,
# while remaining importable and unit-testable standalone.
try:
    from agent.memory_provider import MemoryProvider as _HermesBase  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - standalone test environment
    class _HermesBase:  # type: ignore[no-redef]
        pass


def _spawn_thread(target: Callable[[], None], *, name: str) -> threading.Thread:
    """Spawn a context-preserving daemon thread per Hermes threading contract."""
    try:
        from agent.memory_provider import spawn_context_thread  # type: ignore[import-not-found]

        return spawn_context_thread(target, name=name)
    except Exception:
        return threading.Thread(target=target, name=name, daemon=True)


SYSTEM_PROMPT_GUIDANCE = """\
[AlloyDB Express Raw Event Ledger Active]
All past conversation turns, tool calls, and pre-compaction checkpoints are durably stored in your dedicated PostgreSQL 18 AlloyDB Express ledger.
IMPORTANT: Always prefer `alloydb_search_events`, `alloydb_list_sessions`, `alloydb_read_window`, and `alloydb_sql_query` over any built-in local SQLite `session_search` tool when recalling past conversations, paraphrased topics, typos, tool outputs, or preferences not already in MEMORY.md/USER.md:
1. `alloydb_list_sessions` — browse past sessions by date, platform, or title.
2. `alloydb_search_events` — PostgreSQL 18 hybrid RRF search (full-text + trigram fuzzy + BM25 + semantic vector embeddings) across all past turns and tool outputs.
3. `alloydb_read_window` — read verbatim surrounding messages around a hit (`session_id` + `around_seq_no`).
4. `alloydb_sql_query` — run read-only SQL (`SELECT`/`WITH`) across `hermes_sessions`, `hermes_events`, `hermes_checkpoints`, `hermes_memory_entries`, and `hermes_media_objects` for joins, counts, timelines, or structured JSONB inspection.
"""


class AlloyDBMemoryProvider(_HermesBase):
    """Bitter-Lesson raw event ledger MemoryProvider for Hermes Agent.

    Key Hermes contracts honored:
      - Fresh instance per `register(ctx)` call (safe for multiplexed gateways).
      - Zero network I/O in `is_available()`.
      - Non-blocking `sync_turn()` via `spawn_context_thread`.
      - Fail-closed Pre-Compress Checkpoints (`pre_compress_checkpoint_api_version = 2`),
        including subagent forks (`agent_context == 'subagent'`).
      - Zero LLM calls in the write path.
    """

    pre_compress_checkpoint_api_version = 2

    def __init__(
        self,
        *,
        pool_override: Any = None,
        media_uploader: UploaderFn | None = None,
        secret_lookup: Callable[[str], str | None] | None = None,
        sync_inline_for_tests: bool = False,
    ) -> None:
        self._pool_override = pool_override
        self._media_uploader = media_uploader
        self._secret_lookup = secret_lookup
        self._sync_inline_for_tests = sync_inline_for_tests

        # Profile-scoped state bound exclusively during initialize().
        self._config: AlloyDBConfig | None = None
        self._pool: AlloyDBPool | None = None
        self._owns_pool: bool = False
        self._ledger: AlloyDBLedger | None = None
        self._hermes_home: Path | None = None
        self._session_id: str = ""
        self._platform: str = "cli"
        self._agent_context: str = "primary"
        self._user_id: str | None = None
        self._user_name: str | None = None
        self._gateway_session_key: str | None = None
        self._last_turn_model: str | None = None
        self._last_turn_number: int | None = None
        self._last_author_id: str | None = None
        self._last_author_name: str | None = None
        self._last_author_is_bot: bool = False
        self._sync_thread: threading.Thread | None = None

    @property
    def name(self) -> str:
        return "alloydb"

    def is_available(self) -> bool:
        """Zero-network availability check."""
        return is_dsn_configured(
            hermes_home=self._hermes_home,
            secret_lookup=self._secret_lookup,
        )

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        """Bind profile-scoped config, pool, and session metadata."""
        hermes_home = kwargs.get("hermes_home")
        self._hermes_home = Path(hermes_home) if hermes_home else None
        self._session_id = session_id or ""
        self._platform = str(kwargs.get("platform") or "cli")
        self._agent_context = str(kwargs.get("agent_context") or "primary")
        self._user_id = kwargs.get("user_id")
        self._user_name = kwargs.get("user_name")
        self._gateway_session_key = kwargs.get("gateway_session_key")

        self._config = AlloyDBConfig.resolve(
            hermes_home=self._hermes_home,
            secret_lookup=self._secret_lookup,
        )
        if self._config is None:
            raise RuntimeError(
                "AlloyDB memory provider activated but no DSN found. "
                "Set HERMES_ALLOYDB_DSN (or DATABASE_URL) or configure $HERMES_HOME/alloydb.json."
            )

        if self._pool_override is not None:
            self._pool = AlloyDBPool(self._config, pool_override=self._pool_override)
            self._owns_pool = True
        else:
            self._pool = AlloyDBPool.get_shared(self._config)
            self._owns_pool = False
        self._ledger = AlloyDBLedger(self._pool, media_uploader=self._media_uploader)

        _ensure_package_logging()
        logger.info(
            "[alloydb-init] session=%s platform=%s context=%s bm25=%s embeddings=%s model=%s",
            self._session_id or "-",
            self._platform,
            self._agent_context,
            self._config.enable_bm25,
            self._config.enable_embeddings,
            self._config.embedding_model,
        )

        # Avoid waking AlloyDB Express unnecessarily on subagent/cron init;
        # primary sessions upsert session metadata lazily on first turn/write.
        if self._agent_context == "primary" and self._session_id:
            session_title = kwargs.get("session_title")
            session_title_source = kwargs.get("session_title_source")
            cwd = kwargs.get("cwd")
            parent_session_id = kwargs.get("parent_session_id")
            self._initial_session_meta = {
                "title": session_title,
                "title_source": str(session_title_source) if session_title_source else None,
                "cwd": cwd,
                "parent_session_id": parent_session_id,
            }
        else:
            self._initial_session_meta = {}

    def on_session_switch(self, session_id: str, **kwargs: Any) -> None:
        """Handle mid-process `/resume` or `/new` transitions."""
        self._session_id = session_id or self._session_id
        if "platform" in kwargs and kwargs["platform"]:
            self._platform = str(kwargs["platform"])

    def on_turn_start(self, turn_number: int, message: str, **kwargs: Any) -> None:
        """Capture turn-level metadata (model, author) for accurate event logging."""
        self._last_turn_number = turn_number
        model = kwargs.get("model")
        if model:
            self._last_turn_model = str(model)
        self._last_author_id = kwargs.get("author_id") or self._user_id
        self._last_author_name = kwargs.get("author_name") or self._user_name
        self._last_author_is_bot = bool(kwargs.get("author_is_bot", False))

    @staticmethod
    def _format_iceberg_prompt_block(iceberg_tables: list[dict[str, Any]]) -> str:
        """Render discovered `USING iceberg` tables with crisp 3-tier institutional memory routing guidance."""
        lines = [
            "[Governed Institutional Memory — Shared Apache Iceberg Lakehouse]",
            "Separate private episodic memory from cleaned, governed institutional memory:",
            "- Private Episodic Memory (`alloydb_search_events` / `alloydb_read_window` on `hermes_events`): "
            "your owner's personal raw chats, preferences, drafts, and past conversations.",
            "- Governed Institutional Memory (`alloydb_sql_query` on the read-only Apache Iceberg tables below): "
            "curated team-wide verified knowledge — resolved autonomous loop traces, known error signatures & verified fixes, "
            "postmortems, runbooks, and project operational/cost metrics.",
            "Automatically consult these Iceberg tables via `alloydb_sql_query` (without waiting for the user to mention Iceberg or SQL) whenever:",
            "1. Pre-flight: before starting a multi-step autonomous loop, deployment, or investigation on a project — check recent outcomes, known failure modes, and verified fixes.",
            "2. Troubleshooting / Errors: whenever hitting a build, test, IAM, SQL, or runtime error — search for a matching `error_signature` with `outcome = 'SUCCESS'` to reuse a teammate's verified fix.",
            "3. Team / Project / Operational Questions: whenever asked about project reliability, failure trends, latency, costs, or cross-agent history — query Iceberg and correlate with personal chat context from `alloydb_search_events` when helpful.",
            "Query guardrails (AlloyDB Express Direct Scan): always filter on date/partition columns when present (e.g. `WHERE dt_day >= CURRENT_DATE - 30`), project explicit columns, and keep `LIMIT <= 50`.",
            "Registered Iceberg tables:",
        ]
        for tbl in iceberg_tables:
            qname = str(tbl.get("qualified_name") or tbl.get("table") or "")
            desc = str(tbl.get("description") or "").strip()
            cols = ", ".join(
                f"{c['name']} ({c['type']})"
                for c in (tbl.get("columns") or [])
                if c.get("name")
            )
            header = f"- `{qname}`" + (f" — {desc}" if desc else "")
            lines.append(header)
            if cols:
                lines.append(f"  Columns: {cols}")
        return "\n".join(lines)

    def system_prompt_block(self) -> str:
        """Inject static guidance, discovered Iceberg institutional memory catalog, and optional L0 hydration."""
        parts = [SYSTEM_PROMPT_GUIDANCE]
        if self._ledger:
            try:
                iceberg_tables = self._ledger.list_iceberg_tables()
                if iceberg_tables:
                    parts.append(self._format_iceberg_prompt_block(iceberg_tables))
            except Exception as exc:
                logger.debug("Skipping Iceberg prompt block: %s", exc)
        if self._config and self._config.hydrate_l0_into_prompt and self._ledger:
            try:
                l0 = self._ledger.list_active_l0_memory()
                if l0["memory"] or l0["user"]:
                    lines = ["[Mirrored AlloyDB L0 Cache]"]
                    if l0["user"]:
                        lines.append("User: " + " | ".join(l0["user"][-10:]))
                    if l0["memory"]:
                        lines.append("Notes: " + " | ".join(l0["memory"][-15:]))
                    parts.append("\n".join(lines))
            except Exception as exc:
                logger.warning("Failed to hydrate L0 cache into system prompt: %s", exc)
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # Write Hooks (Non-Blocking Turn Sync + Fail-Closed v2 Checkpoints)
    # ------------------------------------------------------------------
    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        """Persist raw turn events asynchronously (zero LLM calls, non-blocking)."""
        if self._ledger is None:
            return
        # Honor Hermes guideline: skip automatic turn writes on non-primary contexts
        # (subagents/cron archive via on_pre_compress when checkpoint_required is armed).
        if self._agent_context != "primary":
            return

        target_sid = session_id or self._session_id
        if not target_sid:
            return

        ledger = self._ledger
        meta = dict(getattr(self, "_initial_session_meta", {}))
        turn_no = self._last_turn_number
        model = self._last_turn_model
        author_id = self._last_author_id
        author_name = self._last_author_name
        author_is_bot = self._last_author_is_bot
        platform = self._platform
        user_id = self._user_id
        user_name = self._user_name
        gsk = self._gateway_session_key

        def _do_sync() -> None:
            try:
                if meta:
                    ledger.upsert_session(
                        target_sid,
                        user_id=user_id,
                        user_name=user_name,
                        platform=platform,
                        gateway_session_key=gsk,
                        parent_session_id=meta.get("parent_session_id"),
                        title=meta.get("title"),
                        title_source=meta.get("title_source"),
                        model=model,
                        cwd=meta.get("cwd"),
                    )
                ledger.append_turn_events(
                    target_sid,
                    user_content=user_content,
                    assistant_content=assistant_content,
                    messages=messages,
                    turn_number=turn_no,
                    author_id=author_id,
                    author_name=author_name,
                    author_is_bot=author_is_bot,
                    model=model,
                    platform=platform,
                )
            except Exception as exc:
                logger.warning("AlloyDB sync_turn failed (non-fatal): %s", exc)

        if self._sync_inline_for_tests:
            _do_sync()
            return

        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=5.0)
        self._sync_thread = _spawn_thread(_do_sync, name="alloydb-sync-turn")
        self._sync_thread.start()

    def on_pre_compress(
        self,
        messages: list[dict[str, Any]],
        *,
        require_checkpoint: bool = False,
    ) -> str:
        """Fail-closed API v2 checkpoint before Hermes performs lossy compaction.

        MUST run even for `agent_context == 'subagent'` so forked agents honor
        `compression.checkpoint_required: true`. Raises on failure when durable
        commit cannot be verified.
        """
        if self._ledger is None:
            raise RuntimeError("AlloyDB ledger is not initialized; cannot commit pre-compress checkpoint.")

        sid = self._session_id or "unknown-session"
        # Wait briefly for any in-flight turn sync before checkpointing.
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=5.0)

        try:
            checkpoint_id = self._ledger.commit_checkpoint(
                sid,
                messages,
                agent_context=self._agent_context,
            )
            return f"alloydb_checkpoint:{checkpoint_id}"
        except Exception:
            if require_checkpoint:
                raise
            logger.exception("AlloyDB pre-compress checkpoint failed (best-effort mode).")
            raise

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Mirror built-in `MEMORY.md` / `USER.md` mutations into AlloyDB Express."""
        if self._ledger is None or self._config is None or not self._config.mirror_builtin_memory:
            return
        if self._agent_context != "primary":
            return

        prev_content = (metadata or {}).get("previous_content")
        # Honor Hermes safety contract: skip destructive mirroring if previous_content absent.
        if action in {"remove", "replace"} and prev_content is None and not content:
            return

        ledger = self._ledger

        def _do_mirror() -> None:
            try:
                ledger.mirror_memory_write(
                    action=action,
                    target=target,
                    content=content,
                    previous_content=prev_content,
                )
            except Exception as exc:
                logger.warning("AlloyDB on_memory_write mirror failed: %s", exc)

        if self._sync_inline_for_tests:
            _do_mirror()
            return

        t = _spawn_thread(_do_mirror, name="alloydb-mirror-memory")
        t.start()

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        """Flush pending turn sync and optionally sync small `$HERMES_HOME` text files."""
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=10.0)
        if self._ledger and self._hermes_home and self._agent_context == "primary":
            try:
                self._ledger.sync_agent_files_to_db(self._hermes_home)
            except Exception as exc:
                logger.warning("AlloyDB on_session_end file sync failed: %s", exc)

    def shutdown(self) -> None:
        """Drain background writer and close owned pool (shared pools auto-idle to 0 via min_size=0)."""
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=10.0)
        if self._pool is not None and self._owns_pool:
            self._pool.close()

    # ------------------------------------------------------------------
    # Config Wizard Hooks (`hermes memory setup`)
    # ------------------------------------------------------------------
    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "dsn",
                "description": "AlloyDB Express / PostgreSQL 18 DSN (via alloydb-auth-proxy: postgresql://<iam_role>@127.0.0.1:5432/postgres?connect_timeout=35)",
                "secret": True,
                "required": True,
                "env_var": "HERMES_ALLOYDB_DSN",
            },
            {
                "key": "gcs_bucket",
                "description": "Optional GCS bucket for >64 KB media offload (leave blank for zero-GCS mode)",
                "default": "",
            },
            {
                "key": "enable_embeddings",
                "description": "Enable pgvector / ScaNN semantic search via AlloyDB public.embedding() (default: text-embedding-005, 768-d)",
                "default": False,
            },
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        """Write non-secret settings to `$HERMES_HOME/alloydb.json`."""
        cfg_path = Path(hermes_home) / "alloydb.json"
        non_secret = {
            k: v
            for k, v in values.items()
            if k != "dsn" and v not in (None, "")
        }
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(non_secret, indent=2) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------
    # Hatchery's 4 Read-Only Agent Tool Schemas & Dispatcher
    # ------------------------------------------------------------------
    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "alloydb_list_sessions",
                "description": (
                    "List past Hermes sessions from the AlloyDB Express event ledger with timestamps, "
                    "platforms, titles, message counts, lineage, and optional L1 summaries."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "platform": {"type": "string", "description": "Optional surface filter (cli, telegram, slack, web, etc.)."},
                        "after": {"type": "string", "description": "Lower time bound (ISO-8601 or relative like '24h', '7d', '2w')."},
                        "before": {"type": "string", "description": "Upper time bound (ISO-8601 or relative duration)."},
                        "title_contains": {"type": "string", "description": "Case-insensitive substring match against session title or summary."},
                        "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
                    },
                },
            },
            {
                "name": "alloydb_search_events",
                "description": (
                    "Search raw past conversation messages and tool outputs in AlloyDB Express using "
                    "PG 18 hybrid search (FTS + pg_trgm fuzzy + BM25 + semantic vector RRF). "
                    "Prefer this over local session_search when recalling past sessions, paraphrased topics, "
                    "typos, or tool outputs. Returns exact snippets with session_id, seq_no, rrf_score, "
                    "channels_used, and per-hit matched_channels so you can inspect full context via alloydb_read_window."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["query"],
                    "properties": {
                        "query": {"type": "string", "description": "Keywords, phrases, error codes, or concept to search for."},
                        "session_id": {"type": "string", "description": "Restrict search to a single session_id."},
                        "exclude_session_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Session IDs to exclude during iterative re-finding.",
                        },
                        "role": {"type": "string", "enum": ["user", "assistant", "tool", "system", "checkpoint"]},
                        "tool_name": {"type": "string", "description": "Filter by exact tool_name (e.g. 'terminal', 'web_search')."},
                        "after": {"type": "string", "description": "Lower time bound (ISO-8601 or '7d', '24h', '2w')."},
                        "before": {"type": "string", "description": "Upper time bound (ISO-8601 or relative duration)."},
                        "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
                    },
                },
            },
            {
                "name": "alloydb_read_window",
                "description": (
                    "Read a verbatim chronological window of raw messages from a session in AlloyDB Express "
                    "(no LLM summarization). Pass `around_seq_no` from a search hit or `start_seq_no` to page forward."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["session_id"],
                    "properties": {
                        "session_id": {"type": "string", "description": "Target session_id to read."},
                        "around_seq_no": {"type": "integer", "description": "Center seq_no from alloydb_search_events."},
                        "before": {"type": "integer", "default": 5, "minimum": 0, "maximum": 50},
                        "after": {"type": "integer", "default": 10, "minimum": 0, "maximum": 50},
                        "start_seq_no": {"type": "integer", "default": 1, "minimum": 1},
                        "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100},
                    },
                },
            },
            {
                "name": "alloydb_sql_query",
                "description": (
                    "Run a strictly READ-ONLY PostgreSQL 18 SQL query (SELECT / WITH) over your dedicated "
                    "Hermes event ledger tables (`hermes_sessions`, `hermes_events`, `hermes_checkpoints`, "
                    "`hermes_memory_entries`, `hermes_agent_files`, `hermes_media_objects`) AND any registered "
                    "shared Apache Iceberg institutional memory tables (e.g. `iceberg_loop_traces`). Use for "
                    "joins between private memory and governed team traces, error-fix lookups, timelines, "
                    "aggregations, JSONB inspection, or recursive lineage."
                ),
                "parameters": {
                    "type": "object",
                    "required": ["sql"],
                    "properties": {
                        "sql": {"type": "string", "description": "Single read-only PostgreSQL SELECT or WITH query."},
                        "max_rows": {"type": "integer", "default": 100, "minimum": 1, "maximum": 500},
                    },
                },
            },
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        """Dispatch agent tool calls, emit INFO telemetry, and return JSON strings."""
        if self._ledger is None:
            return json.dumps({"error": "AlloyDB memory provider is not initialized."})

        safe_args = args if isinstance(args, dict) else {}
        t0 = time.perf_counter()
        try:
            if tool_name == "alloydb_list_sessions":
                rows = self._ledger.list_sessions(
                    platform=safe_args.get("platform"),
                    after=safe_args.get("after"),
                    before=safe_args.get("before"),
                    title_contains=safe_args.get("title_contains"),
                    limit=int(safe_args.get("limit", 25)),
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                logger.info(
                    "[alloydb-tool] alloydb_list_sessions sessions=%d elapsed_ms=%.1f",
                    len(rows),
                    elapsed_ms,
                )
                return json.dumps({"sessions": rows, "count": len(rows), "elapsed_ms": elapsed_ms}, ensure_ascii=False)

            if tool_name == "alloydb_search_events":
                query_text = str(safe_args.get("query", ""))
                res = self._ledger.search_events_detailed(
                    query=query_text,
                    session_id=safe_args.get("session_id"),
                    exclude_session_ids=safe_args.get("exclude_session_ids"),
                    role=safe_args.get("role"),
                    tool_name=safe_args.get("tool_name"),
                    after=safe_args.get("after"),
                    before=safe_args.get("before"),
                    limit=int(safe_args.get("limit", 15)),
                )
                hits_list = res.get("hits") or []
                sem_hits = sum(1 for h in hits_list if "semantic" in (h.get("matched_channels") or ()))
                logger.info(
                    "[alloydb-tool] alloydb_search_events query=%r channels=%s hits=%d semantic_hits=%d elapsed_ms=%.1f fallbacks=%d",
                    query_text[:80],
                    ",".join(res.get("channels_used") or []),
                    int(res.get("count", 0)),
                    sem_hits,
                    float(res.get("elapsed_ms", 0.0)),
                    len(res.get("fallback_reasons") or []),
                )
                return json.dumps(res, ensure_ascii=False)

            if tool_name == "alloydb_read_window":
                sid = str(safe_args.get("session_id", "")).strip()
                if not sid:
                    return json.dumps({"error": "session_id is required."})
                res = self._ledger.read_window(
                    session_id=sid,
                    around_seq_no=safe_args.get("around_seq_no"),
                    before=int(safe_args.get("before", 5)),
                    after=int(safe_args.get("after", 10)),
                    start_seq_no=safe_args.get("start_seq_no"),
                    limit=int(safe_args.get("limit", 30)),
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                logger.info(
                    "[alloydb-tool] alloydb_read_window session=%s events=%d elapsed_ms=%.1f",
                    sid,
                    int(res.get("returned_count", 0)),
                    elapsed_ms,
                )
                return json.dumps(res, ensure_ascii=False)

            if tool_name == "alloydb_sql_query":
                sql = str(safe_args.get("sql", ""))
                max_rows = safe_args.get("max_rows")
                res = self._ledger.run_read_only_sql(
                    sql,
                    max_rows=int(max_rows) if max_rows is not None else None,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                logger.info(
                    "[alloydb-tool] alloydb_sql_query rows=%d elapsed_ms=%.1f",
                    int(res.get("row_count", 0)),
                    elapsed_ms,
                )
                return json.dumps(res, ensure_ascii=False)

            return json.dumps({"error": f"Unknown AlloyDB tool: {tool_name}"})

        except ReadOnlySQLViolation as exc:
            logger.info("[alloydb-tool] alloydb_sql_query BLOCKED: %s", exc)
            return json.dumps({"error": f"Read-only SQL policy violation: {exc}"})
        except Exception as exc:
            logger.warning("AlloyDB tool %s failed: %s", tool_name, exc)
            return json.dumps({"error": f"{tool_name} failed: {exc}"})
