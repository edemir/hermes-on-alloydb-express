"""Zero-GCS container boot & shutdown helper for Cloud Run deployments.

Replaces the GCS FUSE + 5-second SQLite sync loop with clean AlloyDB Express
boot hydration (`hydrate`) and graceful shutdown flush (`flush`).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .config import AlloyDBConfig
from .db import AlloyDBPool
from .ledger import AlloyDBLedger

logger = logging.getLogger(__name__)


def run_bootstrap(action: str, hermes_home: Path, *, apply_schema: bool = False) -> int:
    cfg = AlloyDBConfig.resolve(hermes_home=hermes_home)
    if cfg is None:
        logger.error("HERMES_ALLOYDB_DSN / DATABASE_URL is not set; skipping %s.", action)
        return 1

    pool = AlloyDBPool(cfg)
    ledger = AlloyDBLedger(pool)
    try:
        if apply_schema:
            sql_file = Path(__file__).resolve().parents[2] / "sql" / "001_schema.sql"
            if sql_file.is_file():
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
    parser = argparse.ArgumentParser(description="Zero-GCS HERMES_HOME boot/shutdown sync via AlloyDB Express")
    parser.add_argument("action", choices=["hydrate", "flush"])
    parser.add_argument(
        "--hermes-home",
        default=os.environ.get("HERMES_HOME", "/tmp/hermes"),
        help="Target HERMES_HOME directory (default: $HERMES_HOME or /tmp/hermes)",
    )
    parser.add_argument(
        "--apply-schema",
        action="store_true",
        help="Apply idempotent 001_schema.sql before hydrating (first boot / Cloud Run init)",
    )
    args = parser.parse_args(argv)
    return run_bootstrap(args.action, Path(args.hermes_home), apply_schema=args.apply_schema)


if __name__ == "__main__":
    sys.exit(main())
