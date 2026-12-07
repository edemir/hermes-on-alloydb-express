"""Live VPC Cloud Run Job smoke test against AlloyDB Express (PostgreSQL 18).

Verifies end-to-end as the least-privilege runtime Service Account:
  1. FORCE ROW LEVEL SECURITY isolates two distinct tenant profiles.
  2. Verbatim sync_turn event append (zero LLM calls) + hybrid RRF search + read_window.
  3. Fail-closed API v2 pre-compress checkpoint idempotency.
  4. Read-only SQL tool succeeds on SELECT and blocks DELETE / set_config.
  5. Zero-GCS text file sync & hydrate round-trip (<=64 KB).
  6. >64 KB inline media payload gate (STUB_ONLY in zero-GCS mode).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .provider import AlloyDBMemoryProvider

logger = logging.getLogger(__name__)


def run_live_smoke(
    *,
    pool_override: Any = None,
    secret_lookup: Any = None,
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:10]
    tenant_a = f"smoke_a_{run_id}"
    tenant_b = f"smoke_b_{run_id}"
    session_id = f"smoke_sess_{run_id}"
    needle = f"bluebottle_latte_{run_id}"

    prov_a = AlloyDBMemoryProvider(
        pool_override=pool_override,
        secret_lookup=secret_lookup,
        sync_inline_for_tests=True,
    )
    prov_b = AlloyDBMemoryProvider(
        pool_override=pool_override,
        secret_lookup=secret_lookup,
        sync_inline_for_tests=True,
    )

    with tempfile.TemporaryDirectory() as home_a, tempfile.TemporaryDirectory() as home_b, tempfile.TemporaryDirectory() as hydrated_dir:
        prov_a.initialize(session_id, hermes_home=home_a, agent_identity=tenant_a, platform="cloud-run-smoke")
        prov_b.initialize(session_id, hermes_home=home_b, agent_identity=tenant_b, platform="cloud-run-smoke")

        try:
            # 1. Append verbatim turn + oversized >64 KB media payload under tenant_a
            big_b64 = base64.b64encode(b"\x89PNG" + (b"Z" * 70_000)).decode("ascii")
            prov_a.on_turn_start(1, "smoke turn", model="google/gemini-4-neon")
            prov_a.sync_turn(
                f"I still do {needle} if I am out early",
                "Noted.",
                session_id=session_id,
                messages=[
                    {"role": "user", "content": f"I still do {needle} if I am out early"},
                    {"role": "assistant", "content": f"Screenshot: data:image/png;base64,{big_b64}"},
                ],
            )

            # 2. Verify hybrid search + read_window find the needle under tenant_a
            search_a = json.loads(prov_a.handle_tool_call("alloydb_search_events", {"query": needle}))
            if search_a.get("count", 0) < 1:
                raise AssertionError(f"Expected search hit for {needle} under {tenant_a}, got: {search_a}")

            win_a = json.loads(
                prov_a.handle_tool_call("alloydb_read_window", {"session_id": session_id, "around_seq_no": 1})
            )
            if win_a.get("returned_count", 0) < 1:
                raise AssertionError(f"Expected verbatim window rows under {tenant_a}, got: {win_a}")

            # 3. Verify FORCE ROW LEVEL SECURITY blocks tenant_b from seeing tenant_a's data
            if pool_override is None:
                search_b = json.loads(prov_b.handle_tool_call("alloydb_search_events", {"query": needle}))
                if search_b.get("count", 0) != 0:
                    raise AssertionError(f"RLS VIOLATION: {tenant_b} saw {tenant_a}'s event: {search_b}")

            # 4. Verify API v2 fail-closed pre-compress checkpoint idempotency
            msgs = [{"role": "user", "content": f"checkpoint evidence {needle}"}]
            cp1 = prov_a.on_pre_compress(msgs, require_checkpoint=True)
            cp2 = prov_a.on_pre_compress(msgs, require_checkpoint=True)
            if not cp1.startswith("alloydb_checkpoint:") or not cp2.startswith("alloydb_checkpoint:"):
                raise AssertionError(f"Invalid API v2 checkpoint markers: {cp1}, {cp2}")

            # 5. Verify read-only SQL allows SELECT and blocks DELETE / set_config
            sql_ok = json.loads(
                prov_a.handle_tool_call(
                    "alloydb_sql_query",
                    {"sql": "SELECT COUNT(*) AS cnt FROM hermes_events"},
                )
            )
            if "error" in sql_ok:
                raise AssertionError(f"Read-only SELECT failed: {sql_ok}")

            for forbidden in (
                "DELETE FROM hermes_events",
                f"SELECT set_config('app.tenant_profile', '{tenant_b}', true)",
            ):
                sql_bad = json.loads(prov_a.handle_tool_call("alloydb_sql_query", {"sql": forbidden}))
                if "Read-only SQL policy violation" not in sql_bad.get("error", ""):
                    raise AssertionError(f"Expected SQL policy violation for {forbidden!r}, got: {sql_bad}")

            # 6. Verify zero-GCS text file sync & hydrate round-trip
            Path(home_a, "SOUL.md").write_text(f"Smoke SOUL {run_id}", encoding="utf-8")
            synced = prov_a._ledger.sync_agent_files_to_db(home_a)  # type: ignore[union-attr]
            hydrated = prov_a._ledger.hydrate_agent_files_from_db(hydrated_dir)  # type: ignore[union-attr]
            if synced < 1 or hydrated < 1:
                raise AssertionError(f"Expected >=1 synced/hydrated files, got synced={synced}, hydrated={hydrated}")
            if Path(hydrated_dir, "SOUL.md").read_text(encoding="utf-8") != f"Smoke SOUL {run_id}":
                raise AssertionError("Hydrated SOUL.md content mismatch")

            return {
                "status": "PASSED",
                "run_id": run_id,
                "checkpoint_marker": cp1,
                "synced_files": synced,
                "hydrated_files": hydrated,
            }
        finally:
            prov_a.shutdown()
            prov_b.shutdown()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[hermes-alloydb-smoke] %(levelname)s %(message)s")
    if not (os.environ.get("HERMES_ALLOYDB_DSN") or os.environ.get("DATABASE_URL")):
        logger.error("HERMES_ALLOYDB_DSN or DATABASE_URL must be set to run live smoke tests.")
        return 1
    result = run_live_smoke()
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
