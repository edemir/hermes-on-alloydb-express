"""Static guardrails & invariant checks for SQL migrations, RRF search, and Cloud Run manifests."""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from hermes_memory_alloydb.config import AlloyDBConfig
from hermes_memory_alloydb.db import AlloyDBPool
from hermes_memory_alloydb.ledger import AlloyDBLedger


class TestSQLAndDeployInvariants(unittest.TestCase):
    def test_base_schema_enforces_rls_and_cardinality_restraint(self) -> None:
        ddl = (REPO_ROOT / "sql" / "001_schema.sql").read_text(encoding="utf-8")

        # Must enforce ENABLE + FORCE ROW LEVEL SECURITY on all 6 tables
        self.assertIn("ENABLE ROW LEVEL SECURITY", ddl)
        self.assertIn("FORCE ROW LEVEL SECURITY", ddl)
        for tbl in (
            "hermes_sessions",
            "hermes_events",
            "hermes_checkpoints",
            "hermes_memory_entries",
            "hermes_agent_files",
            "hermes_media_objects",
        ):
            self.assertIn(f"'{tbl}'", ddl)

        ddl_no_comments = "\n".join(
            line.split("--", 1)[0] for line in ddl.splitlines()
        )

        # Must NOT attach ScaNN, HNSW, or BM25 indexes on empty/small (<2,000 rows) base schema
        self.assertNotRegex(ddl_no_comments, r"(?i)CREATE\s+INDEX.*\bUSING\s+(scann|hnsw|bm25)\b")

        # Must cap text files at <= 64 KB and forbid BYTEA columns
        self.assertIn("byte_size <= 65536", ddl_no_comments)
        self.assertNotRegex(ddl_no_comments, r"(?i)\bBYTEA\b")

    def test_accelerator_sql_is_cardinality_gated_and_safe(self) -> None:
        acc = (REPO_ROOT / "sql" / "002_optional_scann_and_bm25.sql").read_text(encoding="utf-8")
        self.assertIn(">= 2000", acc)
        self.assertIn("quantizer = ''sq8''", acc)
        self.assertIn("USING bm25 (content)", acc)
        self.assertIn("USING rum", acc)
        # Never enable scann.allow_blocked_operations = on
        self.assertNotRegex(acc, r"(?i)allow_blocked_operations\s*['\"]?\s*[,=]\s*['\"]?on")

    def test_bm25_search_sql_uses_negative_score_asc_convention(self) -> None:
        cfg = AlloyDBConfig(dsn="postgresql://user@127.0.0.1:5432/postgres")
        ledger = AlloyDBLedger(AlloyDBPool(cfg))
        sql = ledger.build_search_sql(use_bm25=True, use_semantic=True, filter_clauses=[])

        self.assertIn("(content <@> %(query)s) < 0", sql)
        self.assertIn("ORDER BY (content <@> %(query)s) ASC", sql)
        self.assertNotRegex(sql, r"<@>[^\n]*DESC")
        self.assertIn("google_ml.embedding(", sql)

    def test_cloud_run_manifest_meets_scale_to_zero_and_security_invariants(self) -> None:
        manifest = (REPO_ROOT / "deploy" / "cloud-run" / "service.yaml").read_text(encoding="utf-8")
        self.assertIn('run.googleapis.com/iap-enabled: "true"', manifest)
        self.assertIn('autoscaling.knative.dev/minScale: "0"', manifest)
        self.assertIn('autoscaling.knative.dev/maxScale: "10"', manifest)
        self.assertIn("vpc-access-egress: private-ranges-only", manifest)
        self.assertIn('value: "0"', manifest)  # VIBE_DB_POOL_MIN
        self.assertIn("connect_timeout=35", manifest)
        self.assertIn("--psc", manifest)
        self.assertIn("--auto-iam-authn", manifest)
        self.assertIn("--address=127.0.0.1", manifest)
        self.assertIn("--http-address=0.0.0.0", manifest)
        self.assertIn("--http-port=9090", manifest)
        self.assertIn("path: /startup", manifest)
        # Zero GCS FUSE volume mounts
        self.assertNotIn("gcsfuse", manifest.lower())
        self.assertNotIn("csi:", manifest.lower())

    def test_entrypoint_has_no_background_db_polling_timer(self) -> None:
        ep = (REPO_ROOT / "deploy" / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotRegex(ep, r"while\s+true.*sleep")
        self.assertIn("hermes-alloydb-bootstrap hydrate", ep)
        self.assertIn("hermes-alloydb-bootstrap flush", ep)


if __name__ == "__main__":
    unittest.main()
