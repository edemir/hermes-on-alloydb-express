"""Zero-GCS container boot, shutdown, and admin migration helper for Cloud Run."""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

from .config import AlloyDBConfig
from .db import AlloyDBPool
from .ledger import AlloyDBLedger

logger = logging.getLogger(__name__)

_SAFE_ROLE_RE = re.compile(r"^[A-Za-z0-9._@-]{3,128}$")

RUNTIME_TABLES = (
    "hermes_sessions",
    "hermes_events",
    "hermes_checkpoints",
    "hermes_memory_entries",
    "hermes_agent_files",
    "hermes_media_objects",
)

_CHAT_ROLES = frozenset({"user", "assistant", "tool", "system"})


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _iso_to_epoch(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dt.datetime):
        return value.timestamp()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            parsed = dt.datetime.fromisoformat(iso)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.timestamp()
        except Exception:
            return None
    return None


def find_sql_dir() -> Path:
    """Locate the SQL migrations directory across editable, site-packages, and Docker installs."""
    candidates = [
        Path(os.environ["HERMES_ALLOYDB_SQL_DIR"]) if os.environ.get("HERMES_ALLOYDB_SQL_DIR") else None,
        Path(__file__).resolve().parent / "sql",
        Path("/opt/hermes-alloydb/sql"),
        Path(__file__).resolve().parents[2] / "sql",
        Path.cwd() / "sql",
    ]
    for cand in candidates:
        if cand is not None and (cand / "001_schema.sql").is_file():
            return cand
    raise FileNotFoundError(
        "Could not locate 001_schema.sql. Set HERMES_ALLOYDB_SQL_DIR or run from the repository root."
    )


_LOCAL_WEBAPP_PLATFORMS = frozenset({"", "local", "desktop", "gui", "webapp", "web", "unknown"})
_LOCAL_LEGACY_SURFACES = frozenset({"cli", "tui", "gui", "desktop", "oneshot", "tool", "acp"})


def _resolve_local_owner_subject() -> str | None:
    """Return Hermes's host owner subject (`uid:<n>`) so hydrated local rows pass HTTP delete/resume auth."""
    try:
        from gateway.owner_identity import host_owner_subject  # type: ignore[import-not-found]

        subject = host_owner_subject()
        if subject:
            return str(subject)
    except Exception:
        pass
    if hasattr(os, "getuid"):
        return f"uid:{os.getuid()}"
    return None


def _normalize_hydrated_session_fields(
    sess: dict[str, Any],
    *,
    owner_subject: str | None,
) -> tuple[str, str | None, str | None]:
    """Return `(source, session_key, user_id)` compatible with Hermes's SQLite session authority.

    Hermes's `persistence/sqlite/authority` rejects hydrated `local-*` / webapp rows
    with `404 not_found` / `resume_failed: not found` if:
      - `source` is `"local"` (in `NOT_CLIENT_LABELS`, not `LEGACY_LOCAL_SOURCES`),
      - `session_key` is populated without a local `state_meta` policy receipt, or
      - `user_id` is empty when an HTTP `DELETE`/`PATCH` arrives (`require_history_claim`).

    Normalizing local/webapp rows to `source="gui"`, `session_key=None`, and
    `user_id=host_owner_subject()` makes hydrated sessions cleanly resumable,
    renamable, and deletable across cold restarts.
    """
    sid = str(sess.get("session_id") or "")
    raw_platform = str(sess.get("platform") or "").strip().lower()
    is_local = sid.startswith("local-") or raw_platform in _LOCAL_WEBAPP_PLATFORMS or raw_platform in _LOCAL_LEGACY_SURFACES
    if is_local:
        source = "gui" if (raw_platform in _LOCAL_WEBAPP_PLATFORMS or sid.startswith("local-")) else raw_platform
        return source, None, owner_subject or sess.get("user_id")
    return raw_platform or "gui", sess.get("gateway_session_key"), sess.get("user_id")


def hydrate_sqlite_cache_from_db(
    ledger: AlloyDBLedger,
    hermes_home: str | Path,
    *,
    max_sessions: int = 200,
    store_opener: Callable[[Path], tuple[Any, Any, Any]] | None = None,
    owner_subject: str | None = None,
) -> tuple[int, int]:
    """Rebuild Hermes's disposable local `state.db` UI cache from AlloyDB Express.

    AlloyDB Express (`hermes_sessions` + `hermes_events`) is the single canonical
    source of truth. On Cloud Run cold boot (before `hermes gateway run` starts),
    this hydrates `/tmp/hermes/state.db` via Hermes's own `persistence_assembly`
    API so the Webapp's left-hand chat-history sidebar and clickable sessions
    survive every scale-to-zero recycle with zero binary SQLite syncing.

    Returns `(hydrated_sessions, hydrated_messages)`.
    """
    home = Path(hermes_home).resolve()
    home.mkdir(parents=True, exist_ok=True)

    sessions, events_by_session = ledger.export_sessions_and_events(max_sessions=max_sessions)
    if not sessions:
        return 0, 0

    if store_opener is not None:
        store, new_session_cls, new_message_cls = store_opener(home)
    else:
        hermes_app_root = Path("/opt/hermes")
        if hermes_app_root.is_dir() and str(hermes_app_root) not in sys.path:
            sys.path.insert(0, str(hermes_app_root))
        try:
            from persistence.conversation.messages import NewMessage  # type: ignore[import-not-found]
            from persistence.conversation.sessions import NewSession  # type: ignore[import-not-found]
            from persistence_assembly import open_persistence, profile_scope  # type: ignore[import-not-found]
        except Exception as exc:
            logger.info("Skipping local state.db UI cache hydration (Hermes persistence module unavailable: %s).", exc)
            return 0, 0
        store = open_persistence(profile_scope(home=home))
        new_session_cls = NewSession
        new_message_cls = NewMessage

    resolved_owner = owner_subject if owner_subject is not None else _resolve_local_owner_subject()
    hydrated_sessions = 0
    hydrated_messages = 0
    known_ids: set[str] = set()
    started_at_updates: list[tuple[float, str]] = []

    try:
        for sess in sessions:
            sid = str(sess["session_id"])
            existing = None
            try:
                existing = store.sessions.get(sid)
            except Exception:
                existing = None

            if existing is not None and int(getattr(existing, "message_count", 0) or 0) > 0:
                known_ids.add(sid)
                continue

            parent_id = sess.get("parent_session_id")
            if parent_id and str(parent_id) not in known_ids:
                parent_id = None

            source, session_key, user_id = _normalize_hydrated_session_fields(
                sess,
                owner_subject=resolved_owner,
            )
            spec = new_session_cls(
                session_id=sid,
                source=source,
                model=sess.get("model"),
                cwd=sess.get("cwd"),
                parent_session_id=str(parent_id) if parent_id else None,
                session_key=session_key,
                user_id=user_id,
                display_name=sess.get("user_name"),
            )
            store.sessions.create(spec)
            known_ids.add(sid)
            hydrated_sessions += 1

            title = sess.get("title")
            if title:
                try:
                    store.sessions.set_title(sid, str(title))
                except Exception as exc:
                    logger.debug("Ignoring title restore conflict for %s: %s", sid, exc)

            started_ts = _iso_to_epoch(sess.get("started_at"))
            if started_ts is not None:
                started_at_updates.append((started_ts, sid))

            raw_events = events_by_session.get(sid) or []
            msg_batch: list[Any] = []
            for ev in raw_events:
                role = str(ev.get("role") or "").lower()
                if role not in _CHAT_ROLES:
                    continue
                tcalls = ev.get("tool_calls")
                tcalls_tuple = tuple(tcalls) if isinstance(tcalls, list) else ()
                msg_batch.append(
                    new_message_cls(
                        role=role,
                        content=str(ev.get("content") or ""),
                        timestamp=_iso_to_epoch(ev.get("created_at")),
                        tool_calls=tcalls_tuple,
                        tool_name=ev.get("tool_name"),
                        tool_call_id=ev.get("tool_call_id"),
                    )
                )

            if msg_batch:
                store.messages.append_batch(sid, msg_batch)
                hydrated_messages += len(msg_batch)
    finally:
        try:
            store.close()
        except Exception as exc:
            logger.debug("Ignoring persistence store close error: %s", exc)

    # Preserve original chronological `started_at` timestamps in SQLite so the
    # Webapp sidebar sorts historical sessions by true age rather than boot time.
    state_db_path = home / "state.db"
    if started_at_updates and state_db_path.is_file():
        try:
            with sqlite3.connect(str(state_db_path), timeout=5.0) as conn:
                conn.executemany(
                    "UPDATE sessions SET started_at = ? WHERE id = ?",
                    started_at_updates,
                )
                conn.commit()
        except Exception as exc:
            logger.debug("Could not preserve started_at timestamps in state.db: %s", exc)

    return hydrated_sessions, hydrated_messages


def run_admin_migrate(
    pool: AlloyDBPool,
    ledger: AlloyDBLedger,
    *,
    runtime_role: str,
    connection_limit: int = 120,
    with_accelerators: bool = False,
    reset_schema: bool = False,
) -> None:
    """Apply PG 18 schema, cap runtime role connections (<200 Express limit), and grant DML."""
    if not _SAFE_ROLE_RE.match(runtime_role):
        raise ValueError(f"Invalid AlloyDB runtime role identifier: {runtime_role!r}")

    if reset_schema:
        logger.warning("Resetting Hermes ledger tables (DROP TABLE IF EXISTS ... CASCADE).")
        with pool.transaction() as cur:
            for tbl in reversed(RUNTIME_TABLES):
                cur.execute(f"DROP TABLE IF EXISTS public.{tbl} CASCADE")

    sql_dir = find_sql_dir()
    ledger.apply_sql_file(sql_dir / "001_schema.sql")
    logger.info("Applied 001_schema.sql.")

    if with_accelerators:
        ledger.apply_sql_file(sql_dir / "002_optional_scann_and_bm25.sql")
        logger.info("Applied 002_optional_scann_and_bm25.sql (cardinality-gated).")

    quoted_role = _quote_ident(runtime_role)
    clamped_limit = max(10, min(int(connection_limit), 150))

    with pool.transaction() as cur:
        cur.execute(f"ALTER ROLE {quoted_role} CONNECTION LIMIT {clamped_limit}")
        cur.execute(f"GRANT USAGE ON SCHEMA public TO {quoted_role}")
        for tbl in RUNTIME_TABLES:
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{tbl} TO {quoted_role}")
        # Grant EXECUTE on AlloyDB AI embedding functions when google_ml_integration is installed.
        cur.execute(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'google_ml_integration') THEN
                    EXECUTE 'GRANT EXECUTE ON FUNCTION public.embedding(text, text) TO {quoted_role}';
                    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'google_ml') THEN
                        EXECUTE 'GRANT USAGE ON SCHEMA google_ml TO {quoted_role}';
                        EXECUTE 'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA google_ml TO {quoted_role}';
                    END IF;
                END IF;
            EXCEPTION WHEN OTHERS THEN
                RAISE NOTICE 'Optional google_ml grant skipped: %', SQLERRM;
            END $$;
            """
        )

    iceberg_uri = os.environ.get("HERMES_ALLOYDB_ICEBERG_TRACES_URI", "").strip()
    if iceberg_uri:
        if not re.match(r"^(?:gs|bl)://[A-Za-z0-9._/\-]+$", iceberg_uri):
            raise ValueError(f"Invalid HERMES_ALLOYDB_ICEBERG_TRACES_URI: {iceberg_uri!r}")
        with pool.transaction() as cur:
            cur.execute("DROP TABLE IF EXISTS public.iceberg_loop_traces")
            cur.execute(
                f"""
                CREATE TABLE public.iceberg_loop_traces (
                    trace_id        TEXT,
                    dt_day          DATE,
                    project_name    TEXT,
                    agent_owner     TEXT,
                    loop_type       TEXT,
                    goal_summary    TEXT,
                    outcome         TEXT,
                    error_signature TEXT,
                    fix_summary     TEXT,
                    tools_used      TEXT,
                    step_count      INTEGER,
                    tokens_used     INTEGER,
                    duration_ms     BIGINT,
                    artifact_url    TEXT
                ) USING iceberg WITH (
                    uri = '{iceberg_uri}'
                )
                """
            )
            cur.execute(
                """
                COMMENT ON TABLE public.iceberg_loop_traces IS
                    'Governed institutional memory: cleaned, redacted team autonomous loop traces, verified error fixes, postmortem lessons, and project reliability/cost metrics. Partitioned by dt_day.'
                """
            )
            cur.execute(f"GRANT SELECT ON TABLE public.iceberg_loop_traces TO {quoted_role}")
        logger.info("Registered Apache Iceberg institutional table public.iceberg_loop_traces (%s).", iceberg_uri)

    # Ensure runtime role retains SELECT on any registered USING iceberg tables in public.
    with pool.transaction() as cur:
        cur.execute(
            f"""
            DO $$
            DECLARE
                rec RECORD;
            BEGIN
                FOR rec IN
                    SELECT c.relname
                      FROM pg_class c
                      JOIN pg_namespace n ON n.oid = c.relnamespace
                      JOIN pg_am am ON am.oid = c.relam
                     WHERE n.nspname = 'public'
                       AND am.amname = 'iceberg'
                LOOP
                    EXECUTE format('GRANT SELECT ON TABLE public.%I TO {quoted_role}', rec.relname);
                END LOOP;
            EXCEPTION WHEN OTHERS THEN
                RAISE NOTICE 'Optional Iceberg SELECT grant skipped: %', SQLERRM;
            END $$;
            """
        )

    logger.info(
        "Configured role %s (CONNECTION LIMIT %d + least-privilege DML & embedding grants on %d tables).",
        runtime_role,
        clamped_limit,
        len(RUNTIME_TABLES),
    )

    if os.environ.get("HERMES_ALLOYDB_BACKFILL_EMBEDDINGS", "").strip().lower() in {"1", "true", "yes"}:
        try:
            backfilled = ledger.backfill_missing_embeddings(limit=500)
            logger.info("Backfilled %d historical event embedding(s) using %s.", backfilled, pool.config.embedding_model)
        except Exception as exc:
            logger.warning("Optional historical embedding backfill skipped: %s", exc)


def run_bootstrap(
    action: str,
    hermes_home: Path,
    *,
    apply_schema: bool = False,
    runtime_role: str | None = None,
    with_accelerators: bool = False,
    reset_schema: bool = False,
) -> int:
    cfg = AlloyDBConfig.resolve(hermes_home=hermes_home)
    if cfg is None:
        logger.error("HERMES_ALLOYDB_DSN / DATABASE_URL is not set; skipping %s.", action)
        return 1

    pool = AlloyDBPool(cfg)
    ledger = AlloyDBLedger(pool)
    try:
        if action == "migrate-admin":
            if not runtime_role:
                logger.error("--runtime-role is required for migrate-admin.")
                return 2
            run_admin_migrate(
                pool,
                ledger,
                runtime_role=runtime_role,
                with_accelerators=with_accelerators,
                reset_schema=reset_schema,
            )
            return 0

        if apply_schema:
            if ledger.is_schema_current():
                logger.info("AlloyDB Express schema already current (vector(%d)); skipping DDL.", cfg.embedding_dim)
            else:
                sql_file = find_sql_dir() / "001_schema.sql"
                ledger.apply_sql_file(sql_file)
                logger.info("Applied AlloyDB Express schema (001_schema.sql, vector(%d)).", cfg.embedding_dim)

        if action == "hydrate":
            n = ledger.hydrate_agent_files_from_db(hermes_home)
            logger.info("Hydrated %d text file(s) from AlloyDB Express into %s.", n, hermes_home)
            s_cnt, m_cnt = hydrate_sqlite_cache_from_db(ledger, hermes_home, max_sessions=50)
            logger.info(
                "Hydrated %d session(s) and %d message(s) into local state.db UI cache.",
                s_cnt,
                m_cnt,
            )
        elif action == "flush":
            n = ledger.sync_agent_files_to_db(hermes_home)
            logger.info("Flushed %d text file(s) from %s to AlloyDB Express.", n, hermes_home)
        else:
            logger.error("Unknown bootstrap action: %s", action)
            return 2
        return 0
    finally:
        # Always close immediately so zero idle connections remain open.
        pool.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[hermes-alloydb] %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Zero-GCS HERMES_HOME boot/shutdown/migrate helper via AlloyDB Express")
    parser.add_argument("action", choices=["hydrate", "flush", "migrate-admin"])
    parser.add_argument(
        "--hermes-home",
        default=os.environ.get("HERMES_HOME", "/tmp/hermes"),
        help="Target HERMES_HOME directory (default: $HERMES_HOME or /tmp/hermes)",
    )
    parser.add_argument(
        "--apply-schema",
        action="store_true",
        help="Apply idempotent 001_schema.sql before hydrating",
    )
    parser.add_argument(
        "--runtime-role",
        default=os.environ.get("DB_RUNTIME_ROLE"),
        help="IAM database role to configure in migrate-admin (CONNECTION LIMIT 120 + DML grants)",
    )
    parser.add_argument(
        "--with-accelerators",
        action="store_true",
        help="Also apply cardinality-gated 002_optional_scann_and_bm25.sql in migrate-admin",
    )
    parser.add_argument(
        "--reset-schema",
        action="store_true",
        default=os.environ.get("HERMES_ALLOYDB_RESET_SCHEMA", "").strip().lower() in {"1", "true", "yes"},
        help="Drop existing hermes_* tables before applying 001_schema.sql (for clean schema upgrades)",
    )
    args = parser.parse_args(argv)
    return run_bootstrap(
        args.action,
        Path(args.hermes_home),
        apply_schema=args.apply_schema,
        runtime_role=args.runtime_role,
        with_accelerators=args.with_accelerators,
        reset_schema=args.reset_schema,
    )


if __name__ == "__main__":
    sys.exit(main())
