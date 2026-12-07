"""CLI subcommands for Hermes (`hermes alloydb <status|migrate|hydrate|sync-files|sql>`)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from .config import AlloyDBConfig
from .db import AlloyDBPool
from .ledger import AlloyDBLedger


def _resolve_hermes_home(args: Any) -> Path:
    explicit = getattr(args, "hermes_home", None) or os.environ.get("HERMES_HOME")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".hermes"


def _build_ledger(args: Any) -> tuple[AlloyDBPool, AlloyDBLedger]:
    home = _resolve_hermes_home(args)
    cfg = AlloyDBConfig.resolve(hermes_home=home)
    if cfg is None:
        raise SystemExit(
            "No AlloyDB DSN configured. Set HERMES_ALLOYDB_DSN (or DATABASE_URL) "
            f"or create {home / 'alloydb.json'}."
        )
    pool = AlloyDBPool(cfg)
    return pool, AlloyDBLedger(pool)


def _find_sql_dir() -> Path:
    # Check repo layout first, then installed package neighbors.
    candidates = [
        Path(__file__).resolve().parents[2] / "sql",
        Path.cwd() / "sql",
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    raise SystemExit("Could not locate sql/ migration directory (001_schema.sql).")


def _handle_command(args: argparse.Namespace) -> None:
    sub = getattr(args, "alloydb_command", None)
    home = _resolve_hermes_home(args)

    if sub == "status":
        cfg = AlloyDBConfig.resolve(hermes_home=home)
        if cfg is None:
            print("AlloyDB provider: NOT CONFIGURED (HERMES_ALLOYDB_DSN / DATABASE_URL unset)")
            return
        print(f"Tenant profile : {cfg.tenant_profile}")
        print(f"Pool           : min={cfg.pool_min}, max={cfg.pool_max}, connect_timeout={cfg.connect_timeout}s")
        print(f"GCS media mode : {cfg.gcs_bucket or 'disabled (zero-GCS default)'}")
        print(f"BM25 / Vectors : bm25={cfg.enable_bm25}, embeddings={cfg.enable_embeddings}")
        return

    pool, ledger = _build_ledger(args)
    try:
        if sub == "migrate":
            sql_dir = _find_sql_dir()
            ledger.apply_sql_file(sql_dir / "001_schema.sql")
            print("Applied 001_schema.sql successfully.")
            if getattr(args, "with_accelerators", False):
                ledger.apply_sql_file(sql_dir / "002_optional_scann_and_bm25.sql")
                print("Applied 002_optional_scann_and_bm25.sql (cardinality-gated).")
        elif sub == "hydrate":
            count = ledger.hydrate_agent_files_from_db(home)
            print(f"Hydrated {count} file(s) into {home} from AlloyDB Express.")
        elif sub == "sync-files":
            count = ledger.sync_agent_files_to_db(home)
            print(f"Synced {count} text file(s) from {home} into AlloyDB Express.")
        elif sub == "sql":
            result = ledger.run_read_only_sql(args.query, max_rows=args.max_rows)
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print("Usage: hermes alloydb <status|migrate|hydrate|sync-files|sql>")
    finally:
        pool.close()


def register_cli(subparser: argparse.ArgumentParser) -> None:
    """Register `hermes alloydb ...` subcommands with Hermes CLI."""
    subparser.add_argument("--hermes-home", default=None, help="Override HERMES_HOME path")
    subs = subparser.add_subparsers(dest="alloydb_command")

    subs.add_parser("status", help="Show resolved AlloyDB Express provider configuration (no DB wake)")

    mig = subs.add_parser("migrate", help="Apply PostgreSQL 18 ledger schema to AlloyDB Express")
    mig.add_argument(
        "--with-accelerators",
        action="store_true",
        help="Also apply cardinality-gated BM25, RUM, and ScaNN SQ8 indexes (002_optional_scann_and_bm25.sql)",
    )

    subs.add_parser("hydrate", help="Hydrate SOUL.md, MEMORY.md, USER.md, skills from AlloyDB into HERMES_HOME")
    subs.add_parser("sync-files", help="Sync small text config/memory/skills files (<=64 KB) to AlloyDB")

    sql_p = subs.add_parser("sql", help="Run a read-only RLS-scoped SQL query against the ledger")
    sql_p.add_argument("query", help="Read-only SELECT or WITH query")
    sql_p.add_argument("--max-rows", type=int, default=100)

    subparser.set_defaults(func=_handle_command)
