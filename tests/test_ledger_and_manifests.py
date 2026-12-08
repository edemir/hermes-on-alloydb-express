"""Static guardrails & invariant checks for SQL migrations, RRF search, and Cloud Run manifests."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from hermes_memory_alloydb.config import AlloyDBConfig
from hermes_memory_alloydb.db import AlloyDBPool
from hermes_memory_alloydb.ledger import AlloyDBLedger


class TestSQLAndDeployInvariants(unittest.TestCase):
    def test_base_schema_is_single_owner_and_cardinality_restrained(self) -> None:
        from hermes_memory_alloydb.bootstrap_home import find_sql_dir

        sql_dir = find_sql_dir()
        self.assertEqual(sql_dir, REPO_ROOT / "src" / "hermes_memory_alloydb" / "sql")
        ddl = (sql_dir / "001_schema.sql").read_text(encoding="utf-8")
        ddl_no_comments = "\n".join(
            line.split("--", 1)[0] for line in ddl.splitlines()
        )

        # Single-owner dedicated cluster: no tenant_profile / RLS boilerplate
        self.assertNotIn("ROW LEVEL SECURITY", ddl_no_comments)
        self.assertNotIn("tenant_profile", ddl_no_comments)

        for tbl in (
            "hermes_sessions",
            "hermes_events",
            "hermes_checkpoints",
            "hermes_memory_entries",
            "hermes_agent_files",
            "hermes_media_objects",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {tbl}", ddl_no_comments)

        # Must NOT attach ScaNN, HNSW, or BM25 indexes on empty/small (<2,000 rows) base schema
        self.assertNotRegex(ddl_no_comments, r"(?i)CREATE\s+INDEX.*\bUSING\s+(scann|hnsw|bm25)\b")

        # Must cap text files at <= 64 KB, forbid BYTEA columns, and default to vector(768) for text-embedding-005
        self.assertIn("byte_size <= 65536", ddl_no_comments)
        self.assertNotRegex(ddl_no_comments, r"(?i)\bBYTEA\b")
        self.assertIn("vector(768)", ddl_no_comments)
        self.assertIn("google_ml_integration CASCADE", ddl_no_comments)

    def test_accelerator_sql_is_cardinality_gated_and_safe(self) -> None:
        acc = (REPO_ROOT / "src" / "hermes_memory_alloydb" / "sql" / "002_optional_scann_and_bm25.sql").read_text(encoding="utf-8")
        self.assertIn(">= 2000", acc)
        self.assertIn("quantizer = ''sq8''", acc)
        self.assertIn("USING bm25 (content)", acc)
        self.assertIn("USING rum", acc)
        # Never enable scann.allow_blocked_operations = on
        self.assertNotRegex(acc, r"(?i)allow_blocked_operations\s*['\"]?\s*[,=]\s*['\"]?on")

    def test_bm25_search_sql_uses_negative_score_asc_convention(self) -> None:
        from hermes_memory_alloydb.provider import SYSTEM_PROMPT_GUIDANCE

        cfg = AlloyDBConfig(dsn="postgresql://user@127.0.0.1:5432/postgres")
        self.assertEqual(cfg.embedding_model, "text-embedding-005")
        self.assertEqual(cfg.embedding_dim, 768)
        ledger = AlloyDBLedger(AlloyDBPool(cfg))
        sql = ledger.build_search_sql(use_bm25=True, use_semantic=True, filter_clauses=[])

        self.assertIn("(content <@> %(query)s) < 0", sql)
        self.assertIn("ORDER BY (content <@> %(query)s) ASC", sql)
        self.assertNotRegex(sql, r"<@>[^\n]*DESC")
        self.assertIn("public.embedding(", sql)
        self.assertIn("word_similarity(%(query)s, content)", sql)
        self.assertIn("%(query)s <%% content", sql)
        self.assertNotIn("::vector(768)", sql)
        self.assertIn("fts_rank", sql)
        self.assertIn("trgm_rank", sql)
        self.assertIn("bm25_rank", sql)
        self.assertIn("semantic_rank", sql)
        self.assertIn("semantic_distance", sql)
        self.assertNotIn("tenant_profile", sql)
        self.assertIn("session_search", SYSTEM_PROMPT_GUIDANCE)

    def test_cloud_run_manifest_meets_iap_sso_and_scale_to_zero_invariants(self) -> None:
        manifest = (REPO_ROOT / "deploy" / "cloud-run" / "service.yaml").read_text(encoding="utf-8")
        self.assertIn('run.googleapis.com/iap-enabled: "true"', manifest)
        self.assertIn('run.googleapis.com/cpu-throttling: "false"', manifest)
        self.assertIn('run.googleapis.com/startup-cpu-boost: "true"', manifest)
        self.assertIn('autoscaling.knative.dev/minScale: "0"', manifest)
        self.assertIn('autoscaling.knative.dev/maxScale: "10"', manifest)
        self.assertIn("vpc-access-egress: private-ranges-only", manifest)
        self.assertIn('value: "0"', manifest)  # VIBE_DB_POOL_MIN
        self.assertIn("connect_timeout=35", manifest)
        self.assertIn("HERMES_ALLOYDB_ENABLE_EMBEDDINGS", manifest)
        self.assertIn("--psc", manifest)
        self.assertIn("--auto-iam-authn", manifest)
        self.assertIn("--address=127.0.0.1", manifest)
        self.assertIn("--http-address=0.0.0.0", manifest)
        self.assertIn("--http-port=9090", manifest)
        self.assertIn("path: /startup", manifest)
        # IAP-only SSO: owner email allowlist, zero-SQL health probe, NO Basic Auth / Secret Manager password
        self.assertIn("HERMES_IAP_OWNER_EMAIL", manifest)
        self.assertIn("path: /_iap_proxy/alive", manifest)
        self.assertNotIn("HERMES_DASHBOARD_BASIC_AUTH", manifest)
        self.assertNotIn("WEBAPP_AUTH_SECRET", manifest)
        self.assertNotIn("TENANT_PROFILE", manifest)
        # Zero GCS FUSE volume mounts
        self.assertNotIn("gcsfuse", manifest.lower())
        self.assertNotIn("csi:", manifest.lower())

    def test_cloudbuild_and_cloud_run_jobs_meet_argolis_invariants(self) -> None:
        cb = (REPO_ROOT / "deploy" / "cloud-run" / "cloudbuild.yaml").read_text(encoding="utf-8")
        self.assertIn("CLOUD_LOGGING_ONLY", cb)
        self.assertIn("deploy/docker/Dockerfile", cb)

        mig = (REPO_ROOT / "deploy" / "cloud-run" / "job-migrate.yaml").read_text(encoding="utf-8")
        self.assertIn('serviceAccountName: "${ADMIN_SA_EMAIL}"', mig)
        self.assertIn('args: ["migrate"]', mig)
        self.assertIn("--psc", mig)
        self.assertIn("--auto-iam-authn", mig)

        smoke = (REPO_ROOT / "deploy" / "cloud-run" / "job-smoke.yaml").read_text(encoding="utf-8")
        self.assertIn('serviceAccountName: "${RUNTIME_SA_EMAIL}"', smoke)
        self.assertIn('args: ["smoke"]', smoke)
        self.assertIn("--psc", smoke)
        self.assertIn("--auto-iam-authn", smoke)

    def test_hermes_config_matches_vertex_gemini4_and_loopback_webapp(self) -> None:
        cfg_text = (REPO_ROOT / "deploy" / "cloud-run" / "config.example.yaml").read_text(encoding="utf-8")
        self.assertIn("provider: vertex", cfg_text)
        self.assertIn("default: google/gemini-4-neon", cfg_text)
        self.assertIn("region: global", cfg_text)
        self.assertIn("webapp:", cfg_text)
        self.assertIn("host: 127.0.0.1", cfg_text)
        self.assertIn("port: 9120", cfg_text)
        self.assertIn("provider: alloydb", cfg_text)
        self.assertIn("checkpoint_required: true", cfg_text)

    def test_entrypoint_launches_iap_proxy_without_db_polling_timer(self) -> None:
        ep = (REPO_ROOT / "deploy" / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotRegex(ep, r"while\s+true.*sleep")
        self.assertIn("hermes-alloydb-bootstrap hydrate", ep)
        self.assertIn("hermes-alloydb-bootstrap flush", ep)
        self.assertIn("hermes-alloydb-bootstrap migrate-admin", ep)
        self.assertIn("hermes_memory_alloydb.smoke_test", ep)
        self.assertIn("hermes_memory_alloydb.iap_proxy", ep)
        self.assertIn("HERMES_DASHBOARD_SESSION_TOKEN", ep)

    def test_terraform_blueprint_meets_audit_and_scale_to_zero_invariants(self) -> None:
        tf_dir = REPO_ROOT / "infra" / "terraform"
        main_tf = (tf_dir / "main.tf").read_text(encoding="utf-8")
        main_tf_no_comments = "\n".join(
            line.split("#", 1)[0] for line in main_tf.splitlines()
        )
        vars_tf = (tf_dir / "variables.tf").read_text(encoding="utf-8")

        # Pure declarative HCL: zero hidden local-exec shell hooks & minimal (no extra Cloud Run Jobs)
        self.assertNotIn("local-exec", main_tf_no_comments)
        self.assertNotIn("remote-exec", main_tf_no_comments)
        self.assertNotIn("gcsfuse", main_tf_no_comments.lower())
        self.assertNotIn("google_cloud_run_v2_job", main_tf_no_comments)

        # AlloyDB Express PSC primary + IAM user + ML flags + AlloyDB SA Vertex AI role
        self.assertIn('data "google_alloydb_cluster" "express"', main_tf)
        self.assertIn('resource "google_alloydb_instance" "primary"', main_tf)
        self.assertIn('"alloydb.iam_authentication"', main_tf)
        self.assertIn('user_type      = "ALLOYDB_IAM_USER"', main_tf)
        self.assertIn('resource "google_project_iam_member" "alloydb_vertex"', main_tf)

        # Cloud Run Gen2 + IAP SSO + scale-to-zero + no CPU throttling + auto-schema + embeddings
        self.assertIn("iap_enabled         = true", main_tf)
        self.assertIn("min_instance_count = 0", main_tf)
        self.assertIn("max_instance_count = 10", main_tf)
        self.assertIn("cpu_idle          = false", main_tf)
        self.assertIn("startup_cpu_boost = true", main_tf)
        self.assertIn('name  = "HERMES_ALLOYDB_APPLY_SCHEMA"', main_tf)
        self.assertIn('name  = "HERMES_ALLOYDB_ENABLE_EMBEDDINGS"', main_tf)
        self.assertIn('path = "/_iap_proxy/alive"', main_tf)
        self.assertIn("google_iap_web_cloud_run_service_iam_member", main_tf)

        # Require immutable @sha256 image digest built in deployer's own project
        self.assertIn("@sha256:", vars_tf)


if __name__ == "__main__":
    unittest.main()
