"""PostgreSQL 18 / AlloyDB Express raw event ledger & Bitter-Lesson query engine."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from .config import AlloyDBConfig
from .db import AlloyDBPool
from .media import MediaRecord, UploaderFn, extract_text_and_gate_message
from .sql_guard import validate_read_only_sql

logger = logging.getLogger(__name__)

_REL_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_LTREE_LABEL_RE = re.compile(r"[^A-Za-z0-9_]")

# Relative paths under $HERMES_HOME eligible for zero-GCS text persistence in AlloyDB Express.
SYNC_ROOT_FILES = ("SOUL.md", "config.yaml", "alloydb.json")
SYNC_SUBDIRS = ("memories", "skills", "cron")
SYNC_ALLOWED_EXTS = frozenset({".md", ".yaml", ".yml", ".json", ".toml", ".txt"})


def parse_time_bound(value: str | None, *, now: dt.datetime | None = None) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp or relative duration ('24h', '7d', '2w', '30m')."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None

    ref = now or dt.datetime.now(dt.timezone.utc)
    m = _REL_DURATION_RE.match(raw)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta_map = {
            "s": dt.timedelta(seconds=amount),
            "m": dt.timedelta(minutes=amount),
            "h": dt.timedelta(hours=amount),
            "d": dt.timedelta(days=amount),
            "w": dt.timedelta(weeks=amount),
        }
        return ref - delta_map[unit]

    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed = dt.datetime.fromisoformat(iso)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def sanitize_ltree_label(raw: str) -> str:
    """Convert an arbitrary session_id into a valid PostgreSQL `ltree` label."""
    cleaned = _LTREE_LABEL_RE.sub("_", raw).strip("_")
    if not cleaned:
        return "s_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    if cleaned[0].isdigit():
        cleaned = "s_" + cleaned
    return cleaned[:64]


def compute_sha256(data: str | bytes) -> str:
    payload = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(payload).hexdigest()


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def _rows_to_dicts(cur: Any) -> list[dict[str, Any]]:
    desc = getattr(cur, "description", None) or []
    cols = [d[0] if isinstance(d, (tuple, list)) else getattr(d, "name", f"col_{i}") for i, d in enumerate(desc)]
    rows = cur.fetchall() or []
    result: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, dict):
            result.append({k: _json_safe(v) for k, v in row.items()})
        else:
            result.append({cols[i]: _json_safe(row[i]) for i in range(min(len(cols), len(row)))})
    return result


class AlloyDBLedger:
    """Encapsulates all SQL reads/writes against a single-owner AlloyDB Express ledger."""

    _BM25_CACHE_TTL_SEC = 600.0
    _ICEBERG_CACHE_TTL_SEC = 300.0
    _SEMANTIC_MIN_TIMEOUT_MS = 25_000
    _bm25_cache_lock = threading.Lock()
    _bm25_unavailable_by_dsn: dict[str, float] = {}
    _iceberg_cache_lock = threading.Lock()
    _iceberg_tables_by_dsn: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def __init__(
        self,
        pool: AlloyDBPool,
        *,
        media_uploader: UploaderFn | None = None,
    ) -> None:
        self._pool = pool
        self._config: AlloyDBConfig = pool.config
        self._media_uploader = media_uploader

    @classmethod
    def clear_bm25_cache(cls) -> None:
        """Reset cached BM25 availability state (primarily for tests)."""
        with cls._bm25_cache_lock:
            cls._bm25_unavailable_by_dsn.clear()

    @classmethod
    def clear_iceberg_cache(cls) -> None:
        """Reset cached Iceberg catalog discovery state (primarily for tests)."""
        with cls._iceberg_cache_lock:
            cls._iceberg_tables_by_dsn.clear()

    def _is_bm25_cached_unavailable(self) -> bool:
        with self._bm25_cache_lock:
            until = self._bm25_unavailable_by_dsn.get(self._config.dsn, 0.0)
        return time.monotonic() < until

    def _mark_bm25_unavailable(self) -> None:
        with self._bm25_cache_lock:
            self._bm25_unavailable_by_dsn[self._config.dsn] = time.monotonic() + self._BM25_CACHE_TTL_SEC

    # ------------------------------------------------------------------
    # Schema Migration
    # ------------------------------------------------------------------
    def is_schema_current(self) -> bool:
        """Fast 1-query check: True when all 6 tables and target vector(dim) already exist."""
        target_vec_type = f"vector({self._config.embedding_dim})"
        try:
            with self._pool.transaction(read_only=True, statement_timeout_ms=5000) as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*)
                           FROM pg_class c
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public'
                            AND c.relkind = 'r'
                            AND c.relname = ANY(ARRAY[
                                'hermes_sessions', 'hermes_events', 'hermes_checkpoints',
                                'hermes_memory_entries', 'hermes_agent_files', 'hermes_media_objects'
                            ])) AS table_count,
                        EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') AS has_vector,
                        (SELECT format_type(a.atttypid, a.atttypmod)
                           FROM pg_attribute a
                           JOIN pg_class c ON c.oid = a.attrelid
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                          WHERE n.nspname = 'public'
                            AND c.relname = 'hermes_events'
                            AND a.attname = 'embedding'
                            AND NOT a.attisdropped) AS emb_type
                    """
                )
                row = cur.fetchone()
                if not row or len(row) < 3:
                    return False
                table_count, has_vector, emb_type = int(row[0] or 0), bool(row[1]), row[2]
                if table_count < 6:
                    return False
                if has_vector and emb_type != target_vec_type:
                    return False
                return True
        except Exception:
            return False

    def apply_sql_file(self, sql_path: Path) -> None:
        sql_text = sql_path.read_text(encoding="utf-8")
        # Align hermes_events.embedding dimension to configured embedding_dim (e.g. 768 vs 3072).
        if sql_path.name == "001_schema.sql" and self._config.embedding_dim != 768:
            sql_text = sql_text.replace("vector(768)", f"vector({self._config.embedding_dim})")
        with self._pool.transaction() as cur:
            cur.execute(sql_text)

    # ------------------------------------------------------------------
    # Write Path (Zero LLM Calls — Immutable Event Appends)
    # ------------------------------------------------------------------
    def upsert_session(
        self,
        session_id: str,
        *,
        user_id: str | None = None,
        user_name: str | None = None,
        platform: str = "cli",
        gateway_session_key: str | None = None,
        parent_session_id: str | None = None,
        title: str | None = None,
        title_source: str | None = None,
        model: str | None = None,
        cwd: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        label = sanitize_ltree_label(session_id)
        with self._pool.transaction() as cur:
            lineage_expr = label
            if parent_session_id:
                cur.execute(
                    """
                    SELECT lineage_path::text
                      FROM hermes_sessions
                     WHERE session_id = %s
                    """,
                    (parent_session_id,),
                )
                row = cur.fetchone()
                if row and row[0]:
                    lineage_expr = f"{row[0]}.{label}"

            cur.execute(
                """
                INSERT INTO hermes_sessions (
                    session_id, user_id, user_name, platform,
                    gateway_session_key, parent_session_id, lineage_path,
                    title, title_source, model, cwd, metadata, last_active_at
                )
                VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s::ltree,
                    %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                )
                ON CONFLICT (session_id) DO UPDATE SET
                    user_id = COALESCE(EXCLUDED.user_id, hermes_sessions.user_id),
                    user_name = COALESCE(EXCLUDED.user_name, hermes_sessions.user_name),
                    title = COALESCE(EXCLUDED.title, hermes_sessions.title),
                    title_source = COALESCE(EXCLUDED.title_source, hermes_sessions.title_source),
                    model = COALESCE(EXCLUDED.model, hermes_sessions.model),
                    cwd = COALESCE(EXCLUDED.cwd, hermes_sessions.cwd),
                    last_active_at = clock_timestamp()
                """,
                (
                    session_id,
                    user_id,
                    user_name,
                    platform or "cli",
                    gateway_session_key,
                    parent_session_id,
                    lineage_expr,
                    title,
                    title_source,
                    model,
                    cwd,
                    json.dumps(metadata or {}),
                ),
            )

    def append_turn_events(
        self,
        session_id: str,
        *,
        user_content: str = "",
        assistant_content: str = "",
        messages: list[dict[str, Any]] | None = None,
        turn_number: int | None = None,
        author_id: str | None = None,
        author_name: str | None = None,
        author_is_bot: bool = False,
        model: str | None = None,
        platform: str = "cli",
    ) -> int:
        """Append raw events for a completed turn (verbatim, zero LLM extraction).

        If `messages` is provided (OpenAI-style list including tool calls and
        tool outputs), records every new message sequentially; otherwise records
        the `(user_content, assistant_content)` pair.
        """
        raw_items: list[dict[str, Any]] = []
        if messages:
            for msg in messages:
                if isinstance(msg, dict):
                    raw_items.append(msg)
        else:
            if user_content:
                raw_items.append({"role": "user", "content": user_content})
            if assistant_content:
                raw_items.append({"role": "assistant", "content": assistant_content})

        if not raw_items:
            return 0

        inserted = 0
        embed_event_ids: list[str] = []
        with self._pool.transaction() as cur:
            # Ensure session row exists even if sync_turn fires before explicit session upsert.
            label = sanitize_ltree_label(session_id)
            cur.execute(
                """
                INSERT INTO hermes_sessions (session_id, platform, lineage_path, model)
                VALUES (%s, %s, %s::ltree, %s)
                ON CONFLICT (session_id) DO UPDATE SET
                    model = COALESCE(EXCLUDED.model, hermes_sessions.model),
                    last_active_at = clock_timestamp()
                """,
                (session_id, platform or "cli", label, model),
            )

            cur.execute(
                """
                SELECT COALESCE(MAX(seq_no), 0)
                  FROM hermes_events
                 WHERE session_id = %s
                """,
                (session_id,),
            )
            max_seq_row = cur.fetchone()
            current_max_seq = int(max_seq_row[0]) if max_seq_row and max_seq_row[0] is not None else 0

            # If full conversation `messages` list was passed, only append the new tail beyond
            # already-recorded seq_no to remain idempotent across turns.
            if messages and len(raw_items) > current_max_seq:
                start_seq = current_max_seq + 1
                to_insert = list(enumerate(raw_items[current_max_seq:], start=start_seq))
            elif messages:
                return 0
            else:
                to_insert = list(enumerate(raw_items, start=current_max_seq + 1))

            for seq_no, msg in to_insert:
                role = str(msg.get("role", "user")).lower()
                if role not in {"user", "assistant", "tool", "system", "checkpoint"}:
                    role = "system"

                text, media_records = extract_text_and_gate_message(
                    msg,
                    max_inline_bytes=self._config.max_inline_media_bytes,
                    gcs_bucket=self._config.gcs_bucket,
                    gcs_prefix=self._config.gcs_prefix,
                    uploader=self._media_uploader,
                )
                tool_calls = msg.get("tool_calls")
                tool_name = msg.get("name") or msg.get("tool_name")
                tool_call_id = msg.get("tool_call_id")
                extra_meta = {
                    k: v
                    for k, v in msg.items()
                    if k not in {"role", "content", "tool_calls", "name", "tool_name", "tool_call_id"}
                }
                digest = compute_sha256(
                    json.dumps(
                        {
                            "role": role,
                            "content": text,
                            "tool_name": tool_name,
                            "tool_calls": tool_calls,
                        },
                        sort_keys=True,
                        default=str,
                    )
                )

                cur.execute(
                    """
                    INSERT INTO hermes_events (
                        session_id, seq_no, turn_number, role,
                        author_id, author_name, author_is_bot,
                        tool_name, tool_call_id, content, tool_calls, metadata, content_sha256
                    )
                    VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s::jsonb, %s::jsonb, %s
                    )
                    ON CONFLICT (session_id, seq_no) DO NOTHING
                    RETURNING event_id
                    """,
                    (
                        session_id,
                        seq_no,
                        turn_number,
                        role,
                        author_id if role == "user" else None,
                        author_name if role == "user" else None,
                        author_is_bot if role == "user" else (role == "assistant"),
                        tool_name,
                        tool_call_id,
                        text,
                        json.dumps(tool_calls, default=str) if tool_calls is not None else None,
                        json.dumps(extra_meta, default=str),
                        digest,
                    ),
                )
                ev_row = cur.fetchone()
                event_id = str(ev_row[0]) if ev_row and ev_row[0] else None
                if event_id:
                    inserted += 1
                    self._record_media_objects(cur, session_id=session_id, event_id=event_id, records=media_records)
                    if self._config.enable_embeddings and text.strip():
                        embed_event_ids.append(event_id)

            if inserted > 0:
                cur.execute(
                    """
                    UPDATE hermes_sessions
                       SET message_count = (
                               SELECT COUNT(*) FROM hermes_events
                                WHERE session_id = %s
                           ),
                           last_active_at = clock_timestamp()
                     WHERE session_id = %s
                    """,
                    (session_id, session_id),
                )

        embedded = 0
        if embed_event_ids:
            embedded = self._embed_events_batch(embed_event_ids)

        if inserted > 0:
            logger.info(
                "[alloydb-sync] session=%s events=%d embedded=%d model=%s dim=%d",
                session_id,
                inserted,
                embedded,
                self._config.embedding_model if self._config.enable_embeddings else "disabled",
                self._config.embedding_dim,
            )
        return inserted

    def _embed_events_batch(self, event_ids: list[str]) -> int:
        """Batch-populate embeddings in a separate transaction after raw events commit.

        Keeps raw event inserts fast (~5ms) without holding write locks during Vertex AI RPCs,
        and collapses N serial SAVEPOINT calls into a single PK-indexed UPDATE.
        Non-fatal: raw events are already durably committed if embedding fails.
        """
        if not event_ids:
            return 0
        try:
            with self._pool.transaction(statement_timeout_ms=30_000) as cur:
                cur.execute(
                    """
                    UPDATE hermes_events
                       SET embedding = public.embedding(%s, left(content, 8000))::vector
                     WHERE event_id = ANY(%s::uuid[])
                       AND embedding IS NULL
                       AND length(trim(content)) > 0
                    RETURNING event_id
                    """,
                    (self._config.embedding_model, event_ids),
                )
                return len(cur.fetchall() or [])
        except Exception as exc:
            logger.warning(
                "[alloydb-embed] Batch embedding skipped for %d event(s) (model=%s): %s",
                len(event_ids),
                self._config.embedding_model,
                exc,
            )
            return 0

    def backfill_missing_embeddings(self, *, limit: int = 200) -> int:
        """Backfill NULL embeddings on existing `hermes_events` rows via AlloyDB `public.embedding()`."""
        clamped = max(1, min(int(limit), 2000))
        with self._pool.transaction() as cur:
            cur.execute(
                """
                WITH target AS (
                    SELECT event_id
                      FROM hermes_events
                     WHERE embedding IS NULL
                       AND length(trim(content)) > 0
                     ORDER BY created_at DESC
                     LIMIT %s
                )
                UPDATE hermes_events e
                   SET embedding = public.embedding(%s, left(e.content, 8000))::vector
                  FROM target t
                 WHERE e.event_id = t.event_id
                RETURNING e.event_id
                """,
                (clamped, self._config.embedding_model),
            )
            return len(cur.fetchall() or [])

    def _record_media_objects(
        self,
        cur: Any,
        *,
        session_id: str,
        event_id: str,
        records: list[MediaRecord],
    ) -> None:
        for rec in records:
            cur.execute(
                """
                INSERT INTO hermes_media_objects (
                    session_id, event_id, object_sha256,
                    status, gcs_uri, content_type, byte_size, summary_text
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (object_sha256) DO UPDATE SET
                    status = CASE
                        WHEN hermes_media_objects.status = 'READY' THEN 'READY'
                        ELSE EXCLUDED.status
                    END,
                    gcs_uri = COALESCE(hermes_media_objects.gcs_uri, EXCLUDED.gcs_uri)
                """,
                (
                    session_id,
                    event_id,
                    rec.object_sha256,
                    rec.status,
                    rec.gcs_uri,
                    rec.content_type,
                    rec.byte_size,
                    rec.summary_text,
                ),
            )

    # ------------------------------------------------------------------
    # Fail-Closed Pre-Compress Checkpoint (Hermes API v2)
    # ------------------------------------------------------------------
    def commit_checkpoint(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        *,
        agent_context: str = "primary",
    ) -> str:
        """Durably archive normalized transcript evidence before lossy compaction.

        Idempotent: keyed on `(session_id, transcript_sha256)` so retries after
        a fail-closed block deduplicate cleanly.
        """
        gated_messages: list[dict[str, Any]] = []
        media_records: list[MediaRecord] = []

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            cleaned_text, recs = extract_text_and_gate_message(
                msg,
                max_inline_bytes=self._config.max_inline_media_bytes,
                gcs_bucket=self._config.gcs_bucket,
                gcs_prefix=self._config.gcs_prefix,
                uploader=self._media_uploader,
            )
            media_records.extend(recs)
            gated_messages.append(
                {
                    "role": msg.get("role", "user"),
                    "content": cleaned_text,
                }
            )

        canonical_payload = json.dumps(gated_messages, sort_keys=True, ensure_ascii=False)
        transcript_sha256 = compute_sha256(canonical_payload)

        with self._pool.transaction() as cur:
            cur.execute(
                """
                INSERT INTO hermes_checkpoints (
                    session_id, agent_context,
                    transcript_sha256, message_count, payload
                )
                VALUES (%s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (session_id, transcript_sha256) DO UPDATE SET
                    message_count = EXCLUDED.message_count
                RETURNING checkpoint_id
                """,
                (
                    session_id,
                    agent_context or "primary",
                    transcript_sha256,
                    len(gated_messages),
                    canonical_payload,
                ),
            )
            row = cur.fetchone()
            checkpoint_id = str(row[0]) if row and row[0] else transcript_sha256[:16]

            for rec in media_records:
                cur.execute(
                    """
                    INSERT INTO hermes_media_objects (
                        session_id, object_sha256,
                        status, gcs_uri, content_type, byte_size, summary_text
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (object_sha256) DO NOTHING
                    """,
                    (
                        session_id,
                        rec.object_sha256,
                        rec.status,
                        rec.gcs_uri,
                        rec.content_type,
                        rec.byte_size,
                        rec.summary_text,
                    ),
                )

        return checkpoint_id

    # ------------------------------------------------------------------
    # L0 Memory Mirror & Zero-GCS `$HERMES_HOME` File Sync
    # ------------------------------------------------------------------
    def mirror_memory_write(
        self,
        *,
        action: str,
        target: str,
        content: str,
        previous_content: str | None = None,
    ) -> None:
        normalized_target = "user" if str(target).lower() == "user" else "memory"
        act = str(action).lower()

        with self._pool.transaction() as cur:
            if previous_content:
                prev_sha = compute_sha256(previous_content)
                cur.execute(
                    """
                    UPDATE hermes_memory_entries
                       SET is_active = FALSE, updated_at = clock_timestamp()
                     WHERE target = %s AND entry_sha256 = %s
                    """,
                    (normalized_target, prev_sha),
                )

            if act in {"add", "patch", "replace"} and content:
                entry_sha = compute_sha256(content)
                cur.execute(
                    """
                    INSERT INTO hermes_memory_entries (
                        target, entry_sha256, content, is_active
                    )
                    VALUES (%s, %s, %s, TRUE)
                    ON CONFLICT (target, entry_sha256) DO UPDATE SET
                        is_active = TRUE,
                        updated_at = clock_timestamp()
                    """,
                    (normalized_target, entry_sha, content),
                )
            elif act == "remove" and content and not previous_content:
                entry_sha = compute_sha256(content)
                cur.execute(
                    """
                    UPDATE hermes_memory_entries
                       SET is_active = FALSE, updated_at = clock_timestamp()
                     WHERE target = %s AND entry_sha256 = %s
                    """,
                    (normalized_target, entry_sha),
                )

    def list_active_l0_memory(self) -> dict[str, list[str]]:
        with self._pool.transaction(read_only=True) as cur:
            cur.execute(
                """
                SELECT target, content
                  FROM hermes_memory_entries
                 WHERE is_active = TRUE
                 ORDER BY updated_at ASC
                """
            )
            grouped: dict[str, list[str]] = {"memory": [], "user": []}
            for row in cur.fetchall() or []:
                tgt = str(row[0])
                if tgt in grouped:
                    grouped[tgt].append(str(row[1]))
            return grouped

    def sync_agent_files_to_db(self, hermes_home: str | Path) -> int:
        """Persist small text config, memories, cron, and skills files (<=64 KB) to AlloyDB."""
        root = Path(hermes_home).resolve()
        if not root.is_dir():
            return 0

        candidates: list[Path] = []
        for fname in SYNC_ROOT_FILES:
            p = root / fname
            if p.is_file():
                candidates.append(p)
        for subdir in SYNC_SUBDIRS:
            d = root / subdir
            if d.is_dir():
                for p in d.rglob("*"):
                    if p.is_file() and p.suffix.lower() in SYNC_ALLOWED_EXTS:
                        candidates.append(p)

        synced = 0
        with self._pool.transaction() as cur:
            for path in candidates:
                resolved = path.resolve()
                try:
                    rel_path = resolved.relative_to(root).as_posix()
                except ValueError:
                    continue
                if rel_path.startswith("..") or rel_path.endswith(".env"):
                    continue
                raw_bytes = resolved.read_bytes()
                if len(raw_bytes) > 65_536:
                    logger.warning("Skipping %s (%d bytes > 64 KB Postgres text cap).", rel_path, len(raw_bytes))
                    continue
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue

                sha = compute_sha256(raw_bytes)
                cur.execute(
                    """
                    INSERT INTO hermes_agent_files (
                        rel_path, content, content_sha256, byte_size, updated_at
                    )
                    VALUES (%s, %s, %s, %s, clock_timestamp())
                    ON CONFLICT (rel_path) DO UPDATE SET
                        content = EXCLUDED.content,
                        content_sha256 = EXCLUDED.content_sha256,
                        byte_size = EXCLUDED.byte_size,
                        updated_at = clock_timestamp()
                    WHERE hermes_agent_files.content_sha256 <> EXCLUDED.content_sha256
                    """,
                    (rel_path, text, sha, len(raw_bytes)),
                )
                synced += 1

        return synced

    def hydrate_agent_files_from_db(self, hermes_home: str | Path) -> int:
        """Hydrate persisted `$HERMES_HOME` text files from AlloyDB on container boot."""
        root = Path(hermes_home).resolve()
        root.mkdir(parents=True, exist_ok=True)
        hydrated = 0

        with self._pool.transaction(read_only=True) as cur:
            cur.execute(
                """
                SELECT rel_path, content
                  FROM hermes_agent_files
                 ORDER BY rel_path ASC
                """
            )
            for row in cur.fetchall() or []:
                rel_path, content = str(row[0]), str(row[1])
                if rel_path.startswith("/") or ".." in Path(rel_path).parts:
                    continue
                dest = (root / rel_path).resolve()
                try:
                    dest.relative_to(root)
                except ValueError:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
                hydrated += 1

        return hydrated

    def export_sessions_and_events(
        self,
        *,
        max_sessions: int = 200,
    ) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        """Read recent sessions and their verbatim events from AlloyDB Express (READ ONLY).

        Used on container boot to rebuild Hermes's disposable local `/tmp/hermes/state.db`
        UI sidebar cache directly from the canonical AlloyDB Express ledger.
        """
        clamped = max(1, min(int(max_sessions), 1000))
        with self._pool.transaction(
            read_only=True,
            statement_timeout_ms=self._config.sql_query_timeout_ms,
        ) as cur:
            cur.execute(
                """
                SELECT session_id, user_id, user_name, platform,
                       gateway_session_key, parent_session_id,
                       title, model, cwd, started_at, last_active_at
                  FROM (
                      SELECT session_id, user_id, user_name, platform,
                             gateway_session_key, parent_session_id,
                             title, model, cwd, started_at, last_active_at
                        FROM hermes_sessions
                       ORDER BY last_active_at DESC
                       LIMIT %s
                  ) recent
                 ORDER BY started_at ASC
                """,
                (clamped,),
            )
            sessions = _rows_to_dicts(cur)
            if not sessions:
                return [], {}

            session_ids = [str(s["session_id"]) for s in sessions]
            cur.execute(
                """
                SELECT session_id, seq_no, role, tool_name, tool_call_id,
                       content, tool_calls, created_at
                  FROM hermes_events
                 WHERE session_id = ANY(%s)
                 ORDER BY session_id ASC, seq_no ASC
                """,
                (session_ids,),
            )
            all_events = _rows_to_dicts(cur)

        events_by_session: dict[str, list[dict[str, Any]]] = {sid: [] for sid in session_ids}
        for ev in all_events:
            sid = str(ev["session_id"])
            if sid in events_by_session:
                events_by_session[sid].append(ev)
        return sessions, events_by_session

    def delete_sessions(self, session_ids: list[str] | tuple[str, ...]) -> int:
        """Permanently delete one or more sessions (and cascading events/checkpoints) from AlloyDB Express."""
        cleaned = sorted({str(sid).strip() for sid in (session_ids or ()) if str(sid or "").strip()})
        if not cleaned:
            return 0
        with self._pool.transaction(
            statement_timeout_ms=self._config.sql_query_timeout_ms,
        ) as cur:
            cur.execute(
                "DELETE FROM hermes_sessions WHERE session_id = ANY(%s)",
                (cleaned,),
            )
            deleted = max(0, int(getattr(cur, "rowcount", 0) or 0))
        logger.info("[alloydb-delete] deleted=%d requested=%d ids=%s", deleted, len(cleaned), cleaned)
        return deleted

    # ------------------------------------------------------------------
    # Hatchery's 4 Read-Only Agent Query Tools
    # ------------------------------------------------------------------
    def list_sessions(
        self,
        *,
        platform: str | None = None,
        after: str | None = None,
        before: str | None = None,
        title_contains: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        clamped_limit = max(1, min(int(limit), 100))
        after_dt = parse_time_bound(after)
        before_dt = parse_time_bound(before)

        clauses: list[str] = []
        params: list[Any] = []

        if platform:
            clauses.append("platform = %s")
            params.append(platform)
        if after_dt:
            clauses.append("last_active_at >= %s")
            params.append(after_dt)
        if before_dt:
            clauses.append("started_at <= %s")
            params.append(before_dt)
        if title_contains:
            clauses.append("(title ILIKE %s OR summary ILIKE %s)")
            like_pat = f"%{title_contains}%"
            params.extend([like_pat, like_pat])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(clamped_limit)
        sql = f"""
            SELECT session_id, platform, title, model, message_count,
                   parent_session_id, lineage_path::text AS lineage_path,
                   summary, started_at, last_active_at
              FROM hermes_sessions
              {where_sql}
             ORDER BY last_active_at DESC
             LIMIT %s
        """
        with self._pool.transaction(
            read_only=True,
            statement_timeout_ms=self._config.sql_query_timeout_ms,
        ) as cur:
            cur.execute(sql, tuple(params))
            return _rows_to_dicts(cur)

    def build_search_sql(
        self,
        *,
        use_bm25: bool,
        use_semantic: bool,
        filter_clauses: list[str],
    ) -> str:
        """Build the PG 18 Reciprocal Rank Fusion (RRF) search query.

        Enforces the AlloyDB `pg_textsearch` BM25 sign convention:
        `<@>` returns NEGATIVE scores (more negative = better match), so we
        ALWAYS filter `(content <@> %s) < 0` and order `ASC` (never `DESC`).
        """
        where_extra = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

        ctes: list[str] = []
        unions: list[str] = []
        rrf_terms: list[str] = []
        joins: list[str] = []

        # Channel 1: Full-text tsvector / RUM phrase & keyword relevance
        ctes.append(
            f"""
            fts AS (
                SELECT event_id,
                       ROW_NUMBER() OVER (
                           ORDER BY ts_rank_cd(tsv_content, websearch_to_tsquery('english', %(query)s)) DESC,
                                    created_at DESC
                       ) AS rnk
                  FROM hermes_events
                 WHERE tsv_content @@ websearch_to_tsquery('english', %(query)s)
                   {where_extra}
                 LIMIT 30
            )
            """
        )
        unions.append("SELECT event_id FROM fts")
        rrf_terms.append("COALESCE(1.0 / (60 + fts.rnk), 0.0)")
        joins.append("LEFT JOIN fts USING (event_id)")

        # Channel 2: pg_trgm word_similarity (`<%`, GIN-indexed) for sharp fuzzy/typo matches inside long turns
        ctes.append(
            f"""
            trgm AS (
                SELECT event_id,
                       ROW_NUMBER() OVER (ORDER BY word_similarity(%(query)s, content) DESC, created_at DESC) AS rnk
                  FROM hermes_events
                 WHERE %(query)s <%% content
                   {where_extra}
                 LIMIT 25
            )
            """
        )
        unions.append("SELECT event_id FROM trgm")
        rrf_terms.append("COALESCE(1.0 / (60 + trgm.rnk), 0.0)")
        joins.append("LEFT JOIN trgm USING (event_id)")

        # Channel 3 (AlloyDB Express PG 18): pg_textsearch BM25 (<@> ASC!)
        if use_bm25:
            ctes.append(
                f"""
                bm25 AS (
                    SELECT event_id,
                           ROW_NUMBER() OVER (ORDER BY (content <@> %(query)s) ASC) AS rnk
                      FROM hermes_events
                     WHERE (content <@> %(query)s) < 0
                       {where_extra}
                     ORDER BY (content <@> %(query)s) ASC
                     LIMIT 30
                )
                """
            )
            unions.append("SELECT event_id FROM bm25")
            rrf_terms.append("COALESCE(1.0 / (60 + bm25.rnk), 0.0)")
            joins.append("LEFT JOIN bm25 USING (event_id)")

        # Channel 4 (Optional): Semantic cosine vector search (exact <=> or ScaNN)
        if use_semantic:
            ctes.append(
                f"""
                qvec AS MATERIALIZED (
                    SELECT public.embedding(%(embed_model)s, %(query)s)::vector AS vec
                ),
                sem AS (
                    SELECT event_id,
                           (embedding <=> (SELECT vec FROM qvec)) AS cosine_dist,
                           ROW_NUMBER() OVER (ORDER BY embedding <=> (SELECT vec FROM qvec) ASC) AS rnk
                      FROM hermes_events
                     WHERE embedding IS NOT NULL
                       {where_extra}
                     ORDER BY embedding <=> (SELECT vec FROM qvec) ASC
                     LIMIT 25
                )
                """
            )
            unions.append("SELECT event_id FROM sem")
            rrf_terms.append("COALESCE(1.0 / (60 + sem.rnk), 0.0)")
            joins.append("LEFT JOIN sem USING (event_id)")

        bm25_rank_expr = "bm25.rnk" if use_bm25 else "NULL::bigint"
        sem_rank_expr = "sem.rnk" if use_semantic else "NULL::bigint"
        sem_dist_expr = (
            "round(sem.cosine_dist::numeric, 4)::double precision"
            if use_semantic
            else "NULL::double precision"
        )

        return f"""
            WITH {', '.join(ctes)},
            union_ids AS (
                {' UNION '.join(unions)}
            )
            SELECT e.event_id::text AS event_id,
                   e.session_id,
                   e.seq_no,
                   e.role,
                   e.tool_name,
                   e.created_at,
                   left(e.content, %(snippet_chars)s) AS snippet,
                   ({' + '.join(rrf_terms)}) AS rrf_score,
                   fts.rnk AS fts_rank,
                   trgm.rnk AS trgm_rank,
                   {bm25_rank_expr} AS bm25_rank,
                   {sem_rank_expr} AS semantic_rank,
                   {sem_dist_expr} AS semantic_distance
              FROM union_ids u
              JOIN hermes_events e USING (event_id)
              {' '.join(joins)}
             ORDER BY rrf_score DESC, e.created_at DESC
             LIMIT %(limit)s
        """

    @staticmethod
    def _channels_for(use_bm25: bool, use_semantic: bool) -> list[str]:
        channels = ["fts", "trgm"]
        if use_bm25:
            channels.append("bm25")
        if use_semantic:
            channels.append("semantic")
        return channels

    def search_events_detailed(
        self,
        query: str,
        *,
        session_id: str | None = None,
        exclude_session_ids: list[str] | None = None,
        role: str | None = None,
        tool_name: str | None = None,
        after: str | None = None,
        before: str | None = None,
        limit: int = 15,
        snippet_chars: int = 500,
    ) -> dict[str, Any]:
        """Run PG 18 hybrid RRF search and return hits plus active channel telemetry."""
        requested = self._channels_for(self._config.enable_bm25, self._config.enable_embeddings)
        if not query or not query.strip():
            return {
                "hits": [],
                "count": 0,
                "channels_requested": requested,
                "channels_used": [],
                "fallback_reasons": [],
                "elapsed_ms": 0.0,
            }

        t0 = time.perf_counter()
        clamped_limit = max(1, min(int(limit), 50))
        clamped_snippet = max(100, min(int(snippet_chars), 4000))
        after_dt = parse_time_bound(after)
        before_dt = parse_time_bound(before)

        filter_clauses: list[str] = []
        params: dict[str, Any] = {
            "query": query.strip(),
            "embed_model": self._config.embedding_model,
            "limit": clamped_limit,
            "snippet_chars": clamped_snippet,
        }

        if session_id:
            filter_clauses.append("session_id = %(session_id)s")
            params["session_id"] = session_id
        if exclude_session_ids:
            filter_clauses.append("NOT (session_id = ANY(%(exclude_sids)s))")
            params["exclude_sids"] = list(exclude_session_ids)
        if role:
            filter_clauses.append("role = %(role)s")
            params["role"] = role
        if tool_name:
            filter_clauses.append("tool_name = %(tool_name)s")
            params["tool_name"] = tool_name
        if after_dt:
            filter_clauses.append("created_at >= %(after_dt)s")
            params["after_dt"] = after_dt
        if before_dt:
            filter_clauses.append("created_at <= %(before_dt)s")
            params["before_dt"] = before_dt

        # Skip BM25 probe during the 10-minute TTL window after observing it unavailable
        # (e.g., <2,000 rows where 002_optional_scann_and_bm25.sql is not yet applied)
        # so repeat searches across sessions avoid a wasted failed SQL round-trip + rollback.
        try_bm25 = self._config.enable_bm25 and not self._is_bm25_cached_unavailable()
        fallback_reasons: list[str] = []
        if self._config.enable_bm25 and not try_bm25:
            fallback_reasons.append("bm25: skipped (cached unavailable on <2,000-row table)")

        raw_attempts: list[tuple[bool, bool]] = [
            (try_bm25, self._config.enable_embeddings),
        ]
        if self._config.enable_embeddings:
            raw_attempts.append((False, True))
        if try_bm25:
            raw_attempts.append((True, False))
        raw_attempts.append((False, False))

        attempts: list[tuple[bool, bool]] = []
        for pair in raw_attempts:
            if pair not in attempts:
                attempts.append(pair)

        bm25_failed_this_call = False
        last_exc: Exception | None = None
        for use_bm25, use_sem in attempts:
            if use_bm25 and bm25_failed_this_call:
                continue
            channels = self._channels_for(use_bm25, use_sem)
            sql = self.build_search_sql(
                use_bm25=use_bm25,
                use_semantic=use_sem,
                filter_clauses=filter_clauses,
            )
            # Semantic search invokes AlloyDB's remote Vertex AI gRPC call via
            # google_ml.embedding(). Allow a 25s cold-channel window and omit
            # SET LOCAL TRANSACTION READ ONLY on this hardcoded parameterized SELECT
            # (arbitrary user SQL in run_read_only_sql still enforces READ ONLY).
            timeout_ms = (
                max(self._config.sql_query_timeout_ms, self._SEMANTIC_MIN_TIMEOUT_MS)
                if use_sem
                else self._config.sql_query_timeout_ms
            )
            try:
                with self._pool.transaction(
                    read_only=not use_sem,
                    statement_timeout_ms=timeout_ms,
                ) as cur:
                    cur.execute(sql, params)
                    rows = _rows_to_dicts(cur)

                if bm25_failed_this_call and not use_bm25:
                    self._mark_bm25_unavailable()

                for row in rows:
                    matched = [
                        ch
                        for ch, col in (
                            ("fts", "fts_rank"),
                            ("trgm", "trgm_rank"),
                            ("bm25", "bm25_rank"),
                            ("semantic", "semantic_rank"),
                        )
                        if row.get(col) is not None
                    ]
                    if matched or any(k in row for k in ("fts_rank", "trgm_rank", "bm25_rank", "semantic_rank")):
                        row["matched_channels"] = matched

                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "hits": rows,
                    "count": len(rows),
                    "channels_requested": requested,
                    "channels_used": channels,
                    "fallback_reasons": fallback_reasons,
                    "elapsed_ms": elapsed_ms,
                }
            except Exception as exc:
                last_exc = exc
                if not use_bm25 and not use_sem:
                    raise
                err_first_line = str(exc).splitlines()[0][:160]
                err_low = err_first_line.lower()
                if use_bm25:
                    bm25_failed_this_call = True
                    if "<@>" in err_low or "operator does not exist" in err_low or "pg_textsearch" in err_low or "bm25" in err_low:
                        self._mark_bm25_unavailable()
                reason = f"{'+'.join(channels)}: {err_first_line}"
                fallback_reasons.append(reason)
                if use_sem and not use_bm25:
                    logger.warning(
                        "[alloydb-search] Semantic channel failed (%s); falling back to lexical-only.",
                        err_first_line,
                    )
                else:
                    logger.debug("Hybrid channel set %s unavailable (%s); trying next fallback.", channels, exc)

        if last_exc:
            raise last_exc
        return {
            "hits": [],
            "count": 0,
            "channels_requested": requested,
            "channels_used": [],
            "fallback_reasons": fallback_reasons,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def search_events(
        self,
        query: str,
        *,
        session_id: str | None = None,
        exclude_session_ids: list[str] | None = None,
        role: str | None = None,
        tool_name: str | None = None,
        after: str | None = None,
        before: str | None = None,
        limit: int = 15,
        snippet_chars: int = 500,
    ) -> list[dict[str, Any]]:
        """Run PG 18 hybrid RRF search and return the matching event rows."""
        return self.search_events_detailed(
            query,
            session_id=session_id,
            exclude_session_ids=exclude_session_ids,
            role=role,
            tool_name=tool_name,
            after=after,
            before=before,
            limit=limit,
            snippet_chars=snippet_chars,
        )["hits"]

    def read_window(
        self,
        session_id: str,
        *,
        around_seq_no: int | None = None,
        before: int = 5,
        after: int = 10,
        start_seq_no: int | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Return verbatim chronological events from a session (no summarization)."""
        clamped_limit = max(1, min(int(limit), 100))

        with self._pool.transaction(
            read_only=True,
            statement_timeout_ms=self._config.sql_query_timeout_ms,
        ) as cur:
            cur.execute(
                """
                SELECT session_id, platform, title, model, message_count,
                       parent_session_id, lineage_path::text AS lineage_path,
                       summary, started_at, last_active_at
                  FROM hermes_sessions
                 WHERE session_id = %s
                """,
                (session_id,),
            )
            sess_rows = _rows_to_dicts(cur)
            session_info = sess_rows[0] if sess_rows else None

            if around_seq_no is not None:
                lo = max(1, int(around_seq_no) - max(0, int(before)))
                hi = int(around_seq_no) + max(0, int(after))
                cur.execute(
                    """
                    SELECT event_id::text AS event_id, seq_no, turn_number, role,
                           author_name, tool_name, tool_call_id, content, tool_calls, created_at
                      FROM hermes_events
                     WHERE session_id = %s
                       AND seq_no BETWEEN %s AND %s
                     ORDER BY seq_no ASC
                     LIMIT %s
                    """,
                    (session_id, lo, hi, clamped_limit),
                )
            else:
                start = max(1, int(start_seq_no or 1))
                cur.execute(
                    """
                    SELECT event_id::text AS event_id, seq_no, turn_number, role,
                           author_name, tool_name, tool_call_id, content, tool_calls, created_at
                      FROM hermes_events
                     WHERE session_id = %s
                       AND seq_no >= %s
                     ORDER BY seq_no ASC
                     LIMIT %s
                    """,
                    (session_id, start, clamped_limit),
                )
            events = _rows_to_dicts(cur)

        return {
            "session": session_info,
            "events": events,
            "returned_count": len(events),
        }

    def run_read_only_sql(self, sql: str, *, max_rows: int | None = None) -> dict[str, Any]:
        """Execute an agent-authored read-only SQL query inside a READ ONLY transaction."""
        row_cap = max_rows or self._config.sql_query_max_rows
        wrapped_sql = validate_read_only_sql(sql, max_rows=row_cap)

        with self._pool.transaction(
            read_only=True,
            statement_timeout_ms=self._config.sql_query_timeout_ms,
        ) as cur:
            cur.execute(wrapped_sql)
            rows = _rows_to_dicts(cur)

        return {
            "row_count": len(rows),
            "truncated_at": row_cap if len(rows) >= row_cap else None,
            "rows": rows,
        }

    def list_iceberg_tables(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Auto-discover registered AlloyDB PG 18 `USING iceberg` tables, comments, and columns."""
        now = time.monotonic()
        if not force_refresh:
            with self._iceberg_cache_lock:
                cached = self._iceberg_tables_by_dsn.get(self._config.dsn)
                if cached is not None and now < cached[0]:
                    return [dict(item) for item in cached[1]]

        sql = """
            SELECT n.nspname AS table_schema,
                   c.relname AS table_name,
                   COALESCE(obj_description(c.oid, 'pg_class'), '') AS description,
                   a.attname AS column_name,
                   format_type(a.atttypid, a.atttypmod) AS data_type
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
              JOIN pg_am am ON am.oid = c.relam
              JOIN pg_attribute a ON a.attrelid = c.oid
             WHERE am.amname = 'iceberg'
               AND c.relkind IN ('r', 'p')
               AND n.nspname NOT IN ('pg_catalog', 'information_schema')
               AND a.attnum > 0
               AND NOT a.attisdropped
             ORDER BY n.nspname, c.relname, a.attnum
        """
        tables: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            with self._pool.transaction(
                read_only=True,
                statement_timeout_ms=min(self._config.sql_query_timeout_ms, 5_000),
            ) as cur:
                cur.execute(sql)
                rows = _rows_to_dicts(cur)
            for row in rows:
                schema = str(row.get("table_schema") or "public")
                tname = str(row.get("table_name") or "")
                if not tname:
                    continue
                key = (schema, tname)
                entry = tables.setdefault(
                    key,
                    {
                        "schema": schema,
                        "table": tname,
                        "qualified_name": f"{schema}.{tname}",
                        "description": str(row.get("description") or "").strip(),
                        "columns": [],
                    },
                )
                col_name = str(row.get("column_name") or "")
                col_type = str(row.get("data_type") or "")
                if col_name:
                    entry["columns"].append({"name": col_name, "type": col_type})
        except Exception as exc:
            logger.debug("Iceberg table discovery skipped: %s", exc)
            return []

        result = list(tables.values())
        with self._iceberg_cache_lock:
            self._iceberg_tables_by_dsn[self._config.dsn] = (
                time.monotonic() + self._ICEBERG_CACHE_TTL_SEC,
                result,
            )
        return [dict(item) for item in result]
