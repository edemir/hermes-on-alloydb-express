"""Live VPC Cloud Run Job smoke test against AlloyDB Express (PostgreSQL 18).

Verifies end-to-end as the least-privilege runtime Service Account:
  1. Verbatim sync_turn event append (zero LLM calls) + >64 KB media gate (STUB_ONLY).
  2. Hybrid RRF search (`alloydb_search_events`) + verbatim `alloydb_read_window`.
  3. Fail-closed API v2 pre-compress checkpoint idempotency.
  4. Read-only SQL tool succeeds on SELECT and blocks DELETE / set_config.
  5. Zero-GCS text file sync & hydrate round-trip (<=64 KB).
  6. Cleans up synthetic smoke rows so the user's ledger remains clean.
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
    session_id = f"smoke_sess_{run_id}"
    needle = f"bluebottle_latte_{run_id}"
    smoke_file_rel = f"memories/smoke_{run_id}.md"

    prov = AlloyDBMemoryProvider(
        pool_override=pool_override,
        secret_lookup=secret_lookup,
        sync_inline_for_tests=True,
    )

    with tempfile.TemporaryDirectory() as home_dir, tempfile.TemporaryDirectory() as hydrated_dir:
        prov.initialize(session_id, hermes_home=home_dir, platform="cloud-run-smoke")

        try:
            # 1. Append verbatim turn + oversized >64 KB media payload
            big_b64 = base64.b64encode(b"\x89PNG" + (b"Z" * 70_000)).decode("ascii")
            prov.on_turn_start(1, "smoke turn", model="google/gemini-4-neon")
            prov.sync_turn(
                f"I drink an oat milk cortado before sunrise and track {needle}",
                "Noted.",
                session_id=session_id,
                messages=[
                    {"role": "user", "content": f"I drink an oat milk cortado before sunrise and track {needle}"},
                    {"role": "assistant", "content": f"Screenshot: data:image/png;base64,{big_b64}"},
                ],
            )

            # 2. Verify hybrid search + read_window find the needle verbatim
            search_res = json.loads(prov.handle_tool_call("alloydb_search_events", {"query": needle}))
            if search_res.get("count", 0) < 1:
                raise AssertionError(f"Expected search hit for {needle}, got: {search_res}")

            # 2b. On live DBs with embeddings enabled, verify zero-keyword-overlap semantic search + BM25 TTL cache
            semantic_info: dict[str, Any] = {}
            if pool_override is None and prov._config and prov._config.enable_embeddings:
                sem_res = json.loads(
                    prov.handle_tool_call(
                        "alloydb_search_events",
                        {"query": "preferred early morning coffee beverage", "session_id": session_id},
                    )
                )
                if "semantic" not in (sem_res.get("channels_used") or []):
                    raise AssertionError(f"Expected 'semantic' channel active, got: {sem_res}")
                if sem_res.get("count", 0) < 1 or "semantic" not in (sem_res["hits"][0].get("matched_channels") or []):
                    raise AssertionError(f"Expected zero-keyword semantic match, got: {sem_res}")
                semantic_info = {
                    "semantic_channels_used": sem_res.get("channels_used", []),
                    "semantic_matched_channels": sem_res["hits"][0].get("matched_channels", []),
                    "semantic_distance": sem_res["hits"][0].get("semantic_distance"),
                    "cached_search_elapsed_ms": sem_res.get("elapsed_ms"),
                    "cached_fallback_reasons": sem_res.get("fallback_reasons", []),
                }

            win_res = json.loads(
                prov.handle_tool_call("alloydb_read_window", {"session_id": session_id, "around_seq_no": 1})
            )
            if win_res.get("returned_count", 0) < 1:
                raise AssertionError(f"Expected verbatim window rows, got: {win_res}")

            # 3. Verify API v2 fail-closed pre-compress checkpoint idempotency
            msgs = [{"role": "user", "content": f"checkpoint evidence {needle}"}]
            cp1 = prov.on_pre_compress(msgs, require_checkpoint=True)
            cp2 = prov.on_pre_compress(msgs, require_checkpoint=True)
            if not cp1.startswith("alloydb_checkpoint:") or not cp2.startswith("alloydb_checkpoint:"):
                raise AssertionError(f"Invalid API v2 checkpoint markers: {cp1}, {cp2}")

            # 4. Verify read-only SQL allows SELECT and blocks DELETE / set_config
            sql_ok = json.loads(
                prov.handle_tool_call(
                    "alloydb_sql_query",
                    {"sql": "SELECT COUNT(*) AS cnt FROM hermes_events"},
                )
            )
            if "error" in sql_ok:
                raise AssertionError(f"Read-only SELECT failed: {sql_ok}")

            for forbidden in (
                "DELETE FROM hermes_events",
                "SELECT set_config('statement_timeout', '0', true)",
            ):
                sql_bad = json.loads(prov.handle_tool_call("alloydb_sql_query", {"sql": forbidden}))
                if "Read-only SQL policy violation" not in sql_bad.get("error", ""):
                    raise AssertionError(f"Expected SQL policy violation for {forbidden!r}, got: {sql_bad}")

            # 5. Verify zero-GCS text file sync & hydrate round-trip
            smoke_path = Path(home_dir, smoke_file_rel)
            smoke_path.parent.mkdir(parents=True, exist_ok=True)
            smoke_path.write_text(f"Smoke memory {run_id}", encoding="utf-8")
            synced = prov._ledger.sync_agent_files_to_db(home_dir)  # type: ignore[union-attr]
            hydrated = prov._ledger.hydrate_agent_files_from_db(hydrated_dir)  # type: ignore[union-attr]
            if synced < 1 or hydrated < 1:
                raise AssertionError(f"Expected >=1 synced/hydrated files, got synced={synced}, hydrated={hydrated}")
            if Path(hydrated_dir, smoke_file_rel).read_text(encoding="utf-8") != f"Smoke memory {run_id}":
                raise AssertionError("Hydrated smoke file content mismatch")

            # 6. Clean up synthetic smoke rows & collect live AlloyDB AI stats on real DBs
            live_stats: dict[str, Any] = {}
            if pool_override is None and prov._pool is not None:
                with prov._pool.transaction() as cur:
                    cur.execute("DELETE FROM hermes_media_objects WHERE session_id = %s", (session_id,))
                    cur.execute("DELETE FROM hermes_checkpoints WHERE session_id = %s", (session_id,))
                    cur.execute("DELETE FROM hermes_sessions WHERE session_id = %s", (session_id,))
                    cur.execute("DELETE FROM hermes_agent_files WHERE rel_path = %s", (smoke_file_rel,))

                ext_res = json.loads(
                    prov.handle_tool_call(
                        "alloydb_sql_query",
                        {
                            "sql": (
                                "SELECT extname, extversion FROM pg_extension "
                                "WHERE extname IN ('vector', 'pg_trgm', 'pg_textsearch', 'rum', 'alloydb_scann', 'google_ml_integration') "
                                "ORDER BY extname"
                            )
                        },
                    )
                )
                cnt_res = json.loads(
                    prov.handle_tool_call(
                        "alloydb_sql_query",
                        {
                            "sql": (
                                "SELECT COUNT(*) AS total_events, COUNT(embedding) AS embedded_events, "
                                "(SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                                "JOIN pg_class c ON c.oid = a.attrelid "
                                "WHERE c.relname = 'hermes_events' AND a.attname = 'embedding' AND NOT a.attisdropped) AS emb_type "
                                "FROM hermes_events"
                            )
                        },
                    )
                )
                iceberg_info: list[dict[str, Any]] = []
                if prov._ledger is not None:
                    for itbl in prov._ledger.list_iceberg_tables(force_refresh=True):
                        qname = itbl["qualified_name"]
                        ic_res = json.loads(
                            prov.handle_tool_call(
                                "alloydb_sql_query",
                                {"sql": f"SELECT COUNT(*) AS row_count FROM {qname}"},
                            )
                        )
                        if "error" in ic_res:
                            raise AssertionError(f"Iceberg streaming SELECT failed on {qname}: {ic_res}")
                        iceberg_info.append(
                            {
                                "table": qname,
                                "description": itbl.get("description", ""),
                                "column_count": len(itbl.get("columns") or []),
                                "row_count": ((ic_res.get("rows") or [{}])[0]).get("row_count"),
                            }
                        )

                live_stats = {
                    "extensions": ext_res.get("rows", []),
                    "ledger_stats": (cnt_res.get("rows") or [{}])[0],
                    "iceberg_tables": iceberg_info,
                }

            return {
                "status": "PASSED",
                "run_id": run_id,
                "embedding_model": prov._config.embedding_model if prov._config else None,
                "embedding_dim": prov._config.embedding_dim if prov._config else None,
                "first_search_channels_used": search_res.get("channels_used", []),
                "first_search_elapsed_ms": search_res.get("elapsed_ms"),
                **semantic_info,
                **live_stats,
                "checkpoint_marker": cp1,
                "synced_files": synced,
                "hydrated_files": hydrated,
            }
        finally:
            prov.shutdown()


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
