"""Declarative config panel schema for Hermes Desktop & Dashboard UI."""

from __future__ import annotations

try:
    from plugins.memory.config_schema import (  # type: ignore[import-not-found]
        KIND_BOOL,
        KIND_INT,
        KIND_SECRET,
        KIND_STRING,
        STORAGE_FLAT_JSON,
        ProviderConfigSchema,
        ProviderField,
    )

    CONFIG_SCHEMA = ProviderConfigSchema(
        provider="alloydb",
        title="AlloyDB Express (PostgreSQL 18 Raw Event Ledger)",
        description=(
            "Bitter-Lesson append-only event ledger with fail-closed pre-compress checkpoints, "
            "PG 18 hybrid search (BM25 + FTS + pg_trgm + optional ScaNN), read-only SQL, "
            "and zero-GCS home sync."
        ),
        storage=STORAGE_FLAT_JSON,
        fields=[
            ProviderField(
                key="dsn",
                label="AlloyDB Express DSN",
                kind=KIND_SECRET,
                env_key="HERMES_ALLOYDB_DSN",
                required=True,
                placeholder="postgresql://<iam_role>@127.0.0.1:5432/postgres?connect_timeout=35",
            ),
            ProviderField(
                key="tenant_profile",
                label="Tenant / Profile RLS Namespace",
                kind=KIND_STRING,
                default="default",
            ),
            ProviderField(
                key="gcs_bucket",
                label="Optional GCS Bucket (>64 KB Media Offload)",
                kind=KIND_STRING,
                default="",
                placeholder="Leave blank for zero-GCS mode",
            ),
            ProviderField(
                key="enable_embeddings",
                label="Enable Semantic Embeddings (pgvector / ScaNN)",
                kind=KIND_BOOL,
                default=False,
            ),
            ProviderField(
                key="enable_bm25",
                label="Enable pg_textsearch BM25 Ranking",
                kind=KIND_BOOL,
                default=True,
            ),
            ProviderField(
                key="sql_query_max_rows",
                label="Max Rows per Read-Only SQL Query",
                kind=KIND_INT,
                default=100,
            ),
        ],
    )
except Exception:  # pragma: no cover - outside Hermes host runtime
    CONFIG_SCHEMA = {
        "provider": "alloydb",
        "title": "AlloyDB Express (PostgreSQL 18 Raw Event Ledger)",
        "fields": [
            {"key": "dsn", "secret": True, "env_key": "HERMES_ALLOYDB_DSN", "required": True},
            {"key": "tenant_profile", "default": "default"},
            {"key": "gcs_bucket", "default": ""},
            {"key": "enable_embeddings", "default": False},
            {"key": "enable_bm25", "default": True},
            {"key": "sql_query_max_rows", "default": 100},
        ],
    }
