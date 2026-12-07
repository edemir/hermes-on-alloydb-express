# Hermes Agent on AlloyDB Express (`hermes-on-alloydb-express`)

A **Bitter-Lesson raw event ledger** Memory Provider plugin for [Nous Research's Hermes Agent](https://github.com/NousResearch/hermes-agent) backed by **Google Cloud AlloyDB Express (PostgreSQL 18)**—paired with a **zero-GCS-FUSE Cloud Run Gen2** deployment blueprint featuring **true Google Cloud IAP Single Sign-On** and **Gemini 4 Neon on Vertex AI**.

> **Step-by-Step Codelab:** Follow [docs/codelab.md](docs/codelab.md) (*How to Deploy Hermes Agent on Cloud Run with AlloyDB Express*) for an end-to-end walkthrough from Cloud Shell setup to verifying cold-restart durability.

---

## Why This Exists

1. **The Bitter Lesson for Agent Memory:** Eager ingestion-time extraction (Mem0, Honcho, Supermemory, Hindsight) and nightly "dreaming" wikis make a lossy bet before you know what future questions will matter. With frontier agentic models like **Gemini 4 Neon** (\$0.15/M cached input), storing an **append-only raw event log** with zero LLM calls on write and giving the agent **hybrid search + verbatim window reads + read-only SQL** at query time is cheaper, lossless, and scales directly with model intelligence.
2. **Simple Personal / Project Isolation (1 Owner → 1 Profile → 1 Dedicated Cluster):** Hermes is designed around a personal or single-project agent workspace. Instead of bolting multi-tenant RLS complexity onto one shared database, each deployment gets its own dedicated **AlloyDB Express (PG 18)** cluster (which auto-pauses to \$0 idle compute after 15 minutes) behind **Google Cloud IAP Single Sign-On**.
3. **Zero-GCS-FUSE Cloud Run Gen2:**
   - **Zero-GCS by default:** Persists raw sessions/events, fail-closed pre-compaction checkpoints, L0 `MEMORY.md`/`USER.md` mirrors, and small text config/skills (`<= 64 KB`) directly in PostgreSQL 18—eliminating GCS FUSE and SQLite POSIX lock hacks completely.
   - **Optional GCS API offload for `> 64 KB` media:** If you configure `HERMES_ALLOYDB_GCS_BUCKET`, oversized screenshots/PDFs/audio are uploaded via the GCS API (never FUSE, never `BYTEA`) and stored as `gcs_uri` pointers in `hermes_media_objects`. When unset, oversized inline payloads are deterministically stubbed (`STUB_ONLY`) to protect AlloyDB Express's 20 GB storage cap.
   - **Scale-to-zero safe (\$0 idle compute):** Enforces `pool_min = 0`, `pool_max <= 10`, `connect_timeout = 35s` (riding out ~20s cold wakes), and **zero SQL in Cloud Run probes or background loops** so AlloyDB Express auto-pauses cleanly after 15 minutes of inactivity.

---

## Architecture

```mermaid
flowchart LR
    U["Owner Browser<br/>(Google SSO via IAP)"] --> IAP["Cloud Run Native IAP<br/>(ES256 Signed JWT)"]
    IAP --> PROXY["iap_proxy.py (0.0.0.0:8080)<br/>Verifies ES256 JWT + Owner Email<br/>Injects ephemeral boot token"]
    PROXY -- "Loopback 127.0.0.1:9120<br/>(HTTP + WebSocket)" --> H["Hermes Gateway & Webapp<br/>(Gemini 4 Neon on Vertex AI)"]
    H -- "127.0.0.1:5432<br/>min=0, max=10, timeout=35s" --> P["Sidecar: alloydb-auth-proxy<br/>(--psc --auto-iam-authn)"]
    P -- "Private Service Connect (IAM mTLS)" --> DB["Dedicated AlloyDB Express (PG 18)<br/>BM25 · RUM · pg_trgm · ScaNN<br/>Auto-pauses after 15m idle"]
    H -. "Optional (>64 KB media API only)" .-> GCS["GCS Bucket (gs://.../media/)"]
```

### What the Plugin Implements (`hermes_memory_alloydb`)

| Capability | Implementation |
| :--- | :--- |
| **Hermes `MemoryProvider` ABC** | Fresh instance per `register(ctx)` call, zero network I/O in `is_available()`, lazy pool initialization in `initialize()`. |
| **Zero-LLM Write Path** | `sync_turn(..., messages=...)` runs asynchronously via `spawn_context_thread`, appending verbatim user, assistant, `tool_calls`, and `tool` messages. |
| **Fail-Closed v2 Checkpoints** | Declares `pre_compress_checkpoint_api_version = 2` so `compression.checkpoint_required: true` blocks lossy compaction until AlloyDB Express commits an idempotent digest-keyed checkpoint (including `agent_context="subagent"` forks). |
| **4 Bitter-Lesson Read-Only Tools** | `alloydb_list_sessions`, `alloydb_search_events` (PG 18 RRF over `pg_textsearch` BM25 `<@> ASC` + `tsvector` + `pg_trgm` + optional vector), `alloydb_read_window`, and `alloydb_sql_query` (strict lexical validator + `SET LOCAL TRANSACTION READ ONLY`). |
| **True IAP-Only SSO (`iap_proxy.py`)** | Cryptographically verifies Google's ES256 `X-Goog-IAP-JWT-Assertion` against `gstatic.com/iap/verify/public_key-jwk` + `HERMES_IAP_OWNER_EMAIL` allowlist, then forwards HTTP & WebSockets to loopback `127.0.0.1:9120` with an ephemeral per-boot `HERMES_DASHBOARD_SESSION_TOKEN` (zero second password prompt, zero Secret Manager credential). |
| **Zero-GCS Home & UI Cache Hydration** | `hermes-alloydb-bootstrap hydrate` / `flush` persists `SOUL.md`, `MEMORY.md`, `USER.md`, `config.yaml`, `cron/`, and `skills/*.md` (`<= 64 KB`) in `hermes_agent_files`, and rebuilds Hermes's disposable local `/tmp/hermes/state.db` sidebar cache directly from `hermes_sessions` + `hermes_events` on container boot so Webapp chat history survives scale-to-zero restarts. |

---

## Repository Layout

```text
.
├── pyproject.toml                       # Packaged Hermes plugin (`hermes_agent.memory_providers` entry point + bundled SQL/skills)
├── plugin.yaml                          # Directory plugin manifest
├── src/hermes_memory_alloydb/
│   ├── __init__.py                      # `register(ctx)` entry point + bundled `ledger-query` skill
│   ├── sql/
│   │   ├── 001_schema.sql               # Single-owner PG 18 ledger, checkpoints, L0 mirror, text files, media registry
│   │   └── 002_optional_scann_and_bm25.sql  # Cardinality-gated (>= 2,000 rows) BM25, RUM, and ScaNN SQ8 indexes
│   ├── config.py                        # Config resolver (zero-GCS & scale-to-zero defaults)
│   ├── config_schema.py                 # Hermes Desktop / Dashboard config panel schema
│   ├── db.py                            # Scale-to-zero-safe psycopg3 pool (`min=0`)
│   ├── ledger.py                        # Event appends, v2 checkpoints, RRF search, window reads, file sync
│   ├── media.py                         # >64 KB payload gate (STUB_ONLY default; optional GCS API offload)
│   ├── provider.py                      # `AlloyDBMemoryProvider` (Hermes ABC + API v2 checkpoints + 4 tools)
│   ├── sql_guard.py                     # Strict read-only SQL validator (blocks DML/DDL/set_config/multi-stmt)
│   ├── iap_proxy.py                     # Fail-closed Google Cloud IAP ES256 JWT-verifying SSO reverse proxy
│   ├── cli.py                           # `hermes alloydb <status|migrate|hydrate|sync-files|sql>`
│   ├── bootstrap_home.py                # Cloud Run boot hydration, SIGTERM flush, and admin migrate helper
│   └── smoke_test.py                    # Live VPC Cloud Run Job smoke test against AlloyDB Express PG 18
├── infra/terraform/                     # Auditable pure-HCL Terraform blueprint (plan -> apply -> destroy, zero local-exec)
│   ├── versions.tf                      # Terraform >= 1.6 + Google / Google-Beta providers
│   ├── variables.tf                     # Validated inputs (AlloyDB Express regions, immutable @sha256 digest)
│   ├── main.tf                          # AlloyDB Express PG 18, PSC, Cloud DNS, SAs, Cloud Run Gen2 + IAP SSO
│   ├── outputs.tf                       # Service URL, migrate/smoke commands, PSC details
│   └── terraform.tfvars.example         # Starter variables file
├── deploy/
│   ├── docker/
│   │   ├── Dockerfile                   # Hermes Agent + plugin + `[cloudrun]` extra baked in (zero GCS FUSE)
│   │   └── entrypoint.sh                # Boot hydrate (files + state.db UI cache) + loopback Hermes + IAP SSO proxy
│   ├── gcp/
│   │   └── provision_alloydb_express.sh # Optional bash alternative for AlloyDB Express + PSC + DNS + SAs
│   └── cloud-run/
│       ├── cloudbuild.yaml              # Builds digest-pinned image from source inside your own GCP project
│       ├── service.yaml                 # Reference Cloud Run Gen2 manifest (Hermes + alloydb-auth-proxy, IAP SSO)
│       ├── job-migrate.yaml             # VPC Cloud Run Job (admin SA: schema + CONNECTION LIMIT 120 + DML grants)
│       ├── job-smoke.yaml               # VPC Cloud Run Job (runtime SA: live PG 18 integration verification)
│       ├── config.example.yaml          # Gemini 4 Neon (Vertex AI) + loopback webapp + `provider: alloydb`
│       └── deploy_cloud_run.sh          # Optional bash alternative for Cloud Run deploy + IAP bindings
├── docs/
│   └── codelab.md                       # Step-by-step Google Codelab (claat Markdown)
└── tests/                               # Unit, IAP proxy, & static guardrail tests
```

---

## Quick Start

### 1. Local Plugin Install & Verification

```bash
# Run the test suite (pure Python stdlib unittest)
python3 -m unittest discover -s tests -v

# Install as a self-contained Hermes memory provider (only psycopg3 + psycopg-pool; zero-GCS default)
pip install .

# Optional extras:
pip install ".[gcs]"       # >64 KB GCS media offload SDK
pip install ".[cloudrun]"  # Vertex AI ADC + IAP ES256 JWT verification proxy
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

### 2. Deploy to GCP with Auditable Terraform (Recommended — Zero Third-Party Images)

Build the container **from source in your own GCP project**, inspect every resource via `terraform plan`, apply, and tear down cleanly anytime with `terraform destroy` (see [infra/terraform/README.md](infra/terraform/README.md) for full details):

```bash
# 1. Build from source into your own Artifact Registry & get immutable @sha256 digest
export PROJECT_ID="your-gcp-project"
export REGION="us-west1"
gcloud artifacts repositories create hermes-images --repository-format=docker --location="${REGION}" --project="${PROJECT_ID}"
gcloud builds submit . --project="${PROJECT_ID}" --region="${REGION}" \
  --config=deploy/cloud-run/cloudbuild.yaml \
  --substitutions="_IMAGE_TAG=${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb:latest"

# 2. Review plan & apply pure-HCL Terraform blueprint (12 resources, zero local-exec)
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # set project_id, owner_email, image_digest
terraform init
terraform plan
terraform apply

# Open the printed service_url — schema applies automatically on first boot!
terraform output -raw service_url
```

*(Prefer pure `gcloud` bash scripts without Terraform? [provision_alloydb_express.sh](deploy/gcp/provision_alloydb_express.sh) + [deploy_cloud_run.sh](deploy/cloud-run/deploy_cloud_run.sh) are also included.)*

---

## Security & AlloyDB Express Invariants

- **Physical Isolation + True IAP SSO:** Dedicated AlloyDB Express cluster per owner/project, fronted by native Cloud Run IAP plus in-container ES256 cryptographic JWT verification (`iap_proxy.py`) bound to `HERMES_IAP_OWNER_EMAIL`. Hermes binds strictly to `127.0.0.1:9120` using an ephemeral per-boot token—zero static passwords in Secret Manager.
- **Defense-in-Depth Read-Only Agent SQL:** `alloydb_sql_query` passes through both a lexical/comment-aware validator (`sql_guard.py`, rejecting DML/DDL/multi-statement/`set_config`/`pg_read_file`/`FOR UPDATE`) and PostgreSQL `SET LOCAL TRANSACTION READ ONLY` + `SET LOCAL statement_timeout`.
- **Scale-to-Zero Discipline:** `pool_min = 0`, `pool_max <= 10`, `maxScale = 10` (`<= 100` connections vs. `120` role limit / `200` Express cap), `connect_timeout = 35s`, and zero SQL in Cloud Run probes (`/_iap_proxy/alive`) or background loops.
- **Cardinality Gate:** Base schema (`001_schema.sql`) intentionally omits `USING scann`, `USING hnsw`, and `USING bm25`; `002_optional_scann_and_bm25.sql` checks `COUNT(*) >= 2000` before creating BM25/ScaNN indexes and follows the `pg_textsearch` `<@> ASC` negative-score convention.
