# Hermes Agent on AlloyDB Express (`hermes-on-alloydb-express`)

A **Bitter-Lesson raw event ledger** Memory Provider plugin for [Nous Research's Hermes Agent](https://github.com/NousResearch/hermes-agent) backed by **Google Cloud AlloyDB Express (PostgreSQL 18)**—paired with a **zero-GCS-FUSE Cloud Run Gen2** deployment blueprint tuned for **Gemini 4 Neon on Vertex AI**.

---

## Why This Exists

1. **The Bitter Lesson for Agent Memory:** Eager ingestion-time extraction (Mem0, Honcho, Supermemory, Hindsight) and nightly "dreaming" wikis make a lossy bet before you know what future questions will matter. With frontier agentic models like **Gemini 4 Neon** (\$0.15/M cached input), storing an **append-only raw event log** with zero LLM calls on write and giving the agent **hybrid search + verbatim window reads + read-only SQL** at query time is cheaper, lossless, and scales directly with model intelligence.
2. **Eliminating the SQLite-on-GCSFuse hack on Cloud Run:** Hosting Hermes on Cloud Run with mounted Cloud Storage FUSE breaks SQLite POSIX locks and forces a brittle 5-second `/tmp`↔GCS sync loop that cannot support multi-device, multi-profile, or Bot Mode teams.
3. **AlloyDB Express (`POSTGRES_18`) as the single durable substrate:**
   - **Zero-GCS by default:** Persists raw sessions/events, fail-closed pre-compaction checkpoints, L0 `MEMORY.md`/`USER.md` mirrors, and small text config/skills (`<= 64 KB`) directly in PostgreSQL 18—eliminating GCS FUSE completely.
   - **Optional GCS API offload for `> 64 KB` media:** If you configure `HERMES_ALLOYDB_GCS_BUCKET`, oversized screenshots/PDFs/audio are uploaded via the GCS API (never FUSE, never `BYTEA`) and stored as `gcs_uri` pointers in `hermes_media_objects`. When unset, oversized inline payloads are deterministically stubbed (`STUB_ONLY`) to protect AlloyDB Express's 20 GB storage cap.
   - **Scale-to-zero safe (\$0 idle compute):** Enforces `pool_min = 0`, `pool_max <= 10`, `connect_timeout = 35s` (riding out ~20s cold wakes), and **zero background DB polling** so AlloyDB Express auto-pauses cleanly after 15 minutes of inactivity.

---

## Architecture

```mermaid
flowchart LR
    U["User / Team (IAP + Vertex AI IAM)"] --> H["Cloud Run: Hermes Agent<br/>(Gemini 4 Neon, /tmp/hermes)"]
    H -- "127.0.0.1:5432<br/>min=0, max=10, timeout=35s" --> P["Sidecar: alloydb-auth-proxy<br/>(--psc --auto-iam-authn)"]
    P -- "Private Service Connect (IAM mTLS)" --> DB["AlloyDB Express (PostgreSQL 18)<br/>FORCE RLS · BM25 · RUM · pg_trgm · ScaNN<br/>Auto-pauses after 15m idle"]
    H -. "Optional (>64 KB media API only)" .-> GCS["GCS Bucket (gs://.../media/)"]
```

### What the Plugin Implements (`hermes_memory_alloydb`)

| Capability | Implementation |
| :--- | :--- |
| **Hermes `MemoryProvider` ABC** | Fresh instance per `register(ctx)` call (safe for multiplexed gateways), zero network I/O in `is_available()`, profile-scoped binding in `initialize()`. |
| **Zero-LLM Write Path** | `sync_turn(..., messages=...)` runs asynchronously via `spawn_context_thread`, appending verbatim user, assistant, `tool_calls`, and `tool` messages. |
| **Fail-Closed v2 Checkpoints** | Declares `pre_compress_checkpoint_api_version = 2` so `compression.checkpoint_required: true` blocks lossy compaction until AlloyDB Express commits an idempotent digest-keyed checkpoint (including `agent_context="subagent"` forks). |
| **4 Bitter-Lesson Read-Only Tools** | `alloydb_list_sessions`, `alloydb_search_events` (PG 18 RRF over `pg_textsearch` BM25 `<@> ASC` + `tsvector` + `pg_trgm` + optional vector), `alloydb_read_window`, and `alloydb_sql_query` (strict AST/token validator + `SET LOCAL TRANSACTION READ ONLY` + `FORCE ROW LEVEL SECURITY`). |
| **Zero-GCS Home Sync** | `hermes-alloydb-bootstrap hydrate` / `flush` persists `SOUL.md`, `MEMORY.md`, `USER.md`, `config.yaml`, `cron/`, and `skills/*.md` (`<= 64 KB`) in `hermes_agent_files`. |

---

## Repository Layout

```text
.
├── pyproject.toml                       # Packaged Hermes plugin (`hermes_agent.memory_providers` entry point)
├── plugin.yaml                          # Directory plugin manifest
├── sql/
│   ├── 001_schema.sql                   # PG 18 ledger, checkpoints, L0 mirror, text files, media registry, FORCE RLS
│   └── 002_optional_scann_and_bm25.sql  # Cardinality-gated (>= 2,000 rows) BM25, RUM, and ScaNN SQ8 indexes
├── src/hermes_memory_alloydb/
│   ├── __init__.py                      # `register(ctx)` entry point + bundled `ledger-query` skill
│   ├── config.py                        # Profile-scoped config resolver (zero-GCS & scale-to-zero defaults)
│   ├── config_schema.py                 # Hermes Desktop / Dashboard config panel schema
│   ├── db.py                            # Scale-to-zero-safe psycopg3 pool (`min=0`) + transaction-local RLS
│   ├── ledger.py                        # Event appends, v2 checkpoints, RRF search, window reads, file sync
│   ├── media.py                         # >64 KB payload gate (STUB_ONLY default; optional GCS API offload)
│   ├── provider.py                      # `AlloyDBMemoryProvider` (Hermes ABC + API v2 checkpoints + 4 tools)
│   ├── sql_guard.py                     # Strict read-only SQL validator (blocks DML/DDL/set_config/multi-stmt)
│   ├── cli.py                           # `hermes alloydb <status|migrate|hydrate|sync-files|sql>`
│   └── bootstrap_home.py                # Cloud Run boot hydration & SIGTERM flush helper
├── deploy/
│   ├── docker/
│   │   ├── Dockerfile                   # Hermes Agent + plugin baked in (zero GCS FUSE)
│   │   └── entrypoint.sh                # Boot hydrate + graceful flush (zero idle DB timers)
│   ├── gcp/
│   │   └── provision_alloydb_express.sh # Passwordless IAM AlloyDB Express (PG 18) + PSC + SA setup
│   └── cloud-run/
│       ├── service.yaml                 # 2-container Cloud Run Gen2 (Hermes + alloydb-auth-proxy, IAP, minScale=0)
│       ├── config.example.yaml          # Gemini 4 Neon (Vertex AI) + `provider: alloydb` + `checkpoint_required: true`
│       └── deploy_cloud_run.sh          # Cloud Build + `@sha256` digest-pinned deploy
└── tests/                               # Unit & static guardrail tests (zero external deps required)
```

---

## Quick Start

### 1. Local Plugin Install & Verification

```bash
# Run the test suite (pure Python stdlib unittest)
python3 -m unittest discover -s tests -v

# Install as a packaged Hermes memory provider (zero-GCS default)
pip install -e .

# Optional: enable >64 KB GCS media offload SDK
pip install -e ".[gcs]"
```

Configure Hermes to use the provider:

```bash
hermes config set memory.provider alloydb
hermes config set compression.checkpoint_required true
export HERMES_ALLOYDB_DSN="postgresql://<iam_role>@127.0.0.1:5432/postgres?connect_timeout=35"

# Apply base PG 18 schema
hermes alloydb migrate
```

Once your ledger grows past **2,000 events**, apply the cardinality-gated AlloyDB PG 18 accelerators (`pg_textsearch` BM25, `rum`, and `alloydb_scann` SQ8):

```bash
hermes alloydb migrate --with-accelerators
```

### 2. Provision AlloyDB Express & Deploy to Cloud Run (Zero GCS FUSE)

```bash
export PROJECT_ID="your-gcp-project"
export REGION="us-central1"
export VPC_NETWORK="default"
export VPC_SUBNET="default"
export CLUSTER_ID="hermes-express"
export RUNTIME_SA_ID="sa-hermes-runtime"
export RUNTIME_SA_EMAIL="${RUNTIME_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"

# Optional: omit for zero-GCS mode, or set to offload >64 KB media blobs via GCS API
# export GCS_MEDIA_BUCKET="your-hermes-media-bucket"

# 1. Provision passwordless IAM AlloyDB Express (PG 18) + PSC + Runtime SA
./deploy/gcp/provision_alloydb_express.sh

# 2. Build digest-pinned image & deploy 2-container Cloud Run Gen2 service behind IAP
export IAP_MEMBER="user:you@company.com"
./deploy/cloud-run/deploy_cloud_run.sh
```

---

## Security & AlloyDB Express Invariants

- **Row-Level Security (`FORCE ROW LEVEL SECURITY`):** Every table is isolated by `tenant_profile = current_setting('app.tenant_profile', true)` inside a transaction-local `set_config(..., true)`.
- **Defense-in-Depth Read-Only Agent SQL:** `alloydb_sql_query` passes through both a lexical/comment-aware validator (`sql_guard.py`, rejecting DML/DDL/multi-statement/`set_config`/`pg_read_file`/`FOR UPDATE`) and PostgreSQL `SET LOCAL TRANSACTION READ ONLY` + `SET LOCAL statement_timeout`.
- **Scale-to-Zero Discipline:** `pool_min = 0`, `pool_max <= 10`, `maxScale = 10` (`<= 100` connections vs. `120` role limit / `200` Express cap), `connect_timeout = 35s`, and zero SQL in Cloud Run probes or background loops.
- **Cardinality Gate:** Base schema (`001_schema.sql`) intentionally omits `USING scann`, `USING hnsw`, and `USING bm25`; `002_optional_scann_and_bm25.sql` checks `COUNT(*) >= 2000` before creating BM25/ScaNN indexes and follows the `pg_textsearch` `<@> ASC` negative-score convention.
