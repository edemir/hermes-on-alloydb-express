"""Zero-GCS container boot, shutdown, and admin migration helper for Cloud Run."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path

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


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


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

    logger.info(
        "Configured role %s (CONNECTION LIMIT %d + least-privilege DML grants on %d tables).",
        runtime_role,
        clamped_limit,
        len(RUNTIME_TABLES),
    )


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
            sql_file = find_sql_dir() / "001_schema.sql"
            ledger.apply_sql_file(sql_file)
            logger.info("Verified AlloyDB Express schema (001_schema.sql).")

        if action == "hydrate":
            n = ledger.hydrate_agent_files_from_db(hermes_home)
            logger.info("Hydrated %d text file(s) from AlloyDB Express into %s.", n, hermes_home)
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
