author: Google Cloud & AlloyDB Team
summary: Deploy Nous Research's Hermes Agent on Cloud Run Gen2 with AlloyDB Express (PostgreSQL 18), Google Cloud IAP Single Sign-On, and Gemini 4 Neon on Vertex AI — with zero GCS FUSE, zero SQLite lock hacks, and scale-to-zero idle cost.
id: deploy-hermes-alloydb-express-cloud-run
categories: cloud-run, alloydb, vertex-ai, ai-agents
tags: hermes-agent, alloydb-express, postgresql-18, cloud-run, iap, gemini, terraform
status: Published
feedback link: https://github.com/edemir/hermes-on-alloydb-express/issues

# How to Deploy Hermes Agent on Cloud Run with AlloyDB Express (PostgreSQL 18)

## Introduction
Duration: 03:00

In this codelab, you will deploy [Nous Research's Hermes Agent](https://github.com/NousResearch/hermes-agent) as a personal, self-improving AI agent on **Google Cloud Run (Gen2)** backed by **Google Cloud AlloyDB Express (PostgreSQL 18)**, **Google Cloud Identity-Aware Proxy (IAP) Single Sign-On**, and **Gemini 4 Neon on Vertex AI**.

### Why AlloyDB Express instead of Cloud Run Instances + GCS FUSE?

If you have seen the [Deploy Hermes Agent on Cloud Run instances](https://codelabs.developers.google.com/codelabs/cloud-run/deploy-hermes-cloud-run-instances) codelab, you may recognize the classic tradeoffs of running a stateful agent on serverless compute: Cloud Run Instances stay running 24/7, SQLite cannot safely lock over GCS FUSE without a custom 5-second `/tmp` polling supervisor, authentication relies on a static `admin` password stored in Secret Manager, and past sessions cannot be queried with structured SQL or hybrid search.

This codelab upgrades every layer of that architecture using the `hermes-on-alloydb-express` open-source plugin and minimal Terraform blueprint:

| Dimension | Cloud Run Instances + GCS FUSE | Cloud Run Gen2 + AlloyDB Express (This Codelab) |
| :--- | :--- | :--- |
| **Compute & Idle Cost** | Always-on Cloud Run Instance | **Cloud Run Gen2 Service (`min=0`)** + **AlloyDB Express 15-min auto-pause** ($0 idle compute) |
| **State & Persistence** | GCS FUSE mount + custom 5-second `/tmp`↔GCS SQLite sync loop | **Canonical PostgreSQL 18 ledger** (`hermes_sessions`, `hermes_events`, `hermes_checkpoints`, `hermes_agent_files`) + boot-time rebuild of `/tmp/hermes/state.db` |
| **Authentication** | Static `admin` Basic Auth password in Secret Manager | **True Google Cloud IAP Single Sign-On** + in-container ES256 JWT verification (`iap_proxy.py`) + ephemeral per-boot token |
| **Agent Memory Recall** | Local SQLite FTS only | **4 Bitter-Lesson PG 18 tools** (`alloydb_list_sessions`, `alloydb_search_events` BM25/FTS/trigram RRF, `alloydb_read_window`, read-only `alloydb_sql_query`) |
| **Compaction Safety** | Best-effort local compaction | **Fail-closed API v2 checkpoints** (`compression.checkpoint_required: true`) committed to AlloyDB Express before any lossy compaction |
| **Supply Chain & IaC** | Imperative `gcloud` + external config files | **Build from source** in your own project (`@sha256` digest) + auditable **13-resource pure-HCL Terraform blueprint** (zero `local-exec`) |

### Architecture

```mermaid
flowchart LR
    U["Owner Browser<br/>(Google SSO via IAP)"] --> IAP["Cloud Run Native IAP<br/>(ES256 Signed JWT)"]
    IAP --> PROXY["iap_proxy.py (0.0.0.0:8080)<br/>Verifies ES256 JWT + Owner Email<br/>Seeds ephemeral boot token"]
    PROXY -- "Loopback 127.0.0.1:9120<br/>(HTTP + WebSocket)" --> H["Hermes Gateway & Webapp<br/>(Gemini 4 Neon on Vertex AI)"]
    H -- "127.0.0.1:5432<br/>min=0, max=10, timeout=35s" --> P["Sidecar: alloydb-auth-proxy<br/>(--psc --auto-iam-authn)"]
    P -- "Private Service Connect (IAM mTLS)" --> DB["Dedicated AlloyDB Express (PG 18)<br/>BM25 · RUM · pg_trgm · ScaNN<br/>Auto-pauses after 15m idle"]
    H -. "Optional (>64 KB media API only)" .-> GCS["GCS Bucket (gs://.../media/)"]
```

### What you'll build

* A **digest-pinned Hermes Agent container** built from source in your own Artifact Registry with the `hermes-memory-alloydb` plugin preinstalled.
* A **dedicated AlloyDB Express (PostgreSQL 18)** cluster connected over **Private Service Connect (PSC)** and **AlloyDB IAM authentication** (zero static database passwords).
* A **scale-to-zero Cloud Run Gen2 Service** with the `alloydb-auth-proxy` sidecar, protected by **native Cloud Run IAP SSO** locked exclusively to your Google email.
* A **Hermes Webapp** powered by **Gemini 4 Neon on Vertex AI** whose chat history, skills, `MEMORY.md`, `USER.md`, and fail-closed checkpoints survive every cold restart with zero GCS FUSE.

### What you'll learn

* How the **Bitter-Lesson raw event ledger** replaces lossy ingestion-time memory extraction with lossless PostgreSQL 18 storage and agent-driven search/SQL tools.
* How to keep **AlloyDB Express scale-to-zero safe** (`pool_min=0`, `connect_timeout=35s`, and zero-SQL `/_iap_proxy/alive` health probes).
* How to wire **true zero-password Google Cloud IAP SSO** in front of a WebSocket SPA without a second login prompt.
* How to deploy and cleanly tear down the entire stack with an auditable 13-resource Terraform blueprint.

---

## Setup and Requirements
Duration: 04:00

### Prerequisites

* A **Google Cloud project** with Billing enabled.
* Your project **must belong to a Google Cloud Organization** (required for native Cloud Run IAP Google-managed OAuth).
* IAM permissions to enable APIs, run Cloud Build, create Artifact Registry repositories, provision AlloyDB/PSC/Cloud DNS resources, deploy Cloud Run services, and bind IAP access (e.g., `roles/owner` or scoped equivalents).
* **Google Cloud Shell** (recommended — `gcloud`, `terraform`, `python3`, `git`, and `curl` are preinstalled) or a local workstation with `gcloud` and `terraform >= 1.6`.

### Open Cloud Shell and clone the repository

1. Open [Google Cloud Shell](https://shell.cloud.google.com/) in the Google Cloud console.
2. Clone the repository and enter the workspace directory:

```bash
git clone https://github.com/edemir/hermes-on-alloydb-express.git
cd hermes-on-alloydb-express
```

### Configure environment variables

Set your target project, region, cluster name, service name, and Google login email. Replace the placeholder values for `PROJECT_ID` and `OWNER_EMAIL`:

```bash
export PROJECT_ID="your-gcp-project-id"
export OWNER_EMAIL="you@your-company.com"
export REGION="us-west1"
export CLUSTER_ID="hermes-express"
export SERVICE_NAME="hermes-alloydb"

gcloud config set project "${PROJECT_ID}"
```

<aside class="negative">
<strong>AlloyDB Express region requirement:</strong> Do <strong>not</strong> use <code>us-central1</code>. AlloyDB Express is currently available in <code>us-west1</code>, <code>europe-west2</code>, <code>asia-southeast1</code>, <code>asia-east1</code>, <code>asia-east2</code>, <code>asia-northeast1</code>, and <code>australia-southeast1</code>. This codelab uses <code>us-west1</code>.
</aside>

### Enable Private Google Access on your VPC subnet

Direct VPC Egress on Cloud Run routes traffic to your AlloyDB Express Private Service Connect (PSC) endpoint through your VPC subnet. Ensure Private Google Access is enabled on the `default` subnet in `${REGION}`:

```bash
gcloud services enable compute.googleapis.com --project="${PROJECT_ID}"

gcloud compute networks subnets update default \
  --region="${REGION}" \
  --enable-private-ip-google-access \
  --project="${PROJECT_ID}"
```

<aside class="positive">
<strong>Using a custom VPC?</strong> If your organization replaces the <code>default</code> network with a custom VPC/subnet, keep that subnet name handy — you can override <code>vpc_network</code> and <code>vpc_subnet</code> in <code>terraform.tfvars</code> in Step 6.
</aside>

---

## Tour the AlloyDB Express Memory Architecture
Duration: 04:00

Before provisioning cloud infrastructure, spend two minutes inspecting the three core design pieces in the repository you just cloned.

### 1. The 6-table PostgreSQL 18 schema (`001_schema.sql`)

Open `src/hermes_memory_alloydb/sql/001_schema.sql` to see how all agent state fits cleanly into six single-owner PostgreSQL 18 tables — with **zero `BYTEA` blobs** and **zero premature ANN/BM25 indexes**:

```bash
grep -E "^CREATE TABLE" src/hermes_memory_alloydb/sql/001_schema.sql
```

You should see:

```text
CREATE TABLE IF NOT EXISTS hermes_sessions (
CREATE TABLE IF NOT EXISTS hermes_events (
CREATE TABLE IF NOT EXISTS hermes_checkpoints (
CREATE TABLE IF NOT EXISTS hermes_memory_entries (
CREATE TABLE IF NOT EXISTS hermes_agent_files (
CREATE TABLE IF NOT EXISTS hermes_media_objects (
```

* **`hermes_sessions` & `hermes_events`**: Append-only canonical transcript using PostgreSQL 18 native `uuidv7()` keys, `ltree` session/subagent lineage, generated `TSVECTOR` (`tsv_content`), `pg_trgm` trigram indexes, and a `vector(768)` embedding column (`text-embedding-005`, 4× smaller and faster than 3072-d). **Zero LLM calls happen on write.**
* **`hermes_checkpoints`**: Idempotent, digest-keyed snapshots for Hermes Memory Provider API v2 (`pre_compress_checkpoint_api_version = 2`). When `compression.checkpoint_required: true` is set, Hermes refuses to run lossy context compaction until AlloyDB Express commits the raw checkpoint.
* **`hermes_memory_entries`**: Durable mirror of Hermes's bounded L0 `MEMORY.md` and `USER.md` hot caches.
* **`hermes_agent_files`**: Zero-GCS text store capped at `<= 64 KB` per file (`CHECK (byte_size >= 0 AND byte_size <= 65536)`), persisting `SOUL.md`, `MEMORY.md`, `USER.md`, `config.yaml`, `cron/`, and `skills/*.md`.
* **`hermes_media_objects`**: `> 64 KB` payload gate (`STUB_ONLY` by default so inline screenshots/PDFs never bloat AlloyDB Express's 20 GB storage cap; optionally offloads to a GCS bucket via the GCS API if `HERMES_ALLOYDB_GCS_BUCKET` is configured).

### 2. Hermes configuration (`deploy/cloud-run/config.example.yaml`)

Inspect the default Hermes configuration baked into the container:

```bash
cat deploy/cloud-run/config.example.yaml
```

Notice four deliberate settings:

* `model.provider: vertex` and `model.default: google/gemini-4-neon` with `vertex.region: global` — uses Cloud Run's IAM service account automatically (no API keys to rotate).
* `webapp.host: 127.0.0.1` and `webapp.port: 9120` — Hermes **never** binds directly to a public interface; all traffic arrives through `iap_proxy.py` on `0.0.0.0:8080`.
* `memory.provider: alloydb` — activates `AlloyDBMemoryProvider`, registering `alloydb_list_sessions`, `alloydb_search_events`, `alloydb_read_window`, and `alloydb_sql_query`.
* `compression.checkpoint_required: true` — enforces fail-closed durability before compaction.

### 3. Run the local unit & guardrail test suite

Verify the plugin, SQL read-only guard, IAP ES256 proxy logic, and Terraform/SQL static guardrails locally using Python's standard library (zero external dependencies required):

```bash
python3 -m unittest discover -s tests -v
```

All 31 tests should pass (`OK`), confirming that DML/DDL injection attempts, premature ANN indexes, and unauthenticated IAP requests are blocked before you deploy anything to GCP.

---

## Build Your Digest-Pinned Container Image from Source
Duration: 06:00

Instead of pulling an opaque prebuilt container image from a third-party registry, you will build the container **from source inside your own Google Cloud project** using Cloud Build and pin Terraform to its immutable `@sha256` digest.

### 1. Enable build and registry APIs

```bash
gcloud services enable \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  alloydb.googleapis.com \
  --project="${PROJECT_ID}"
```

### 2. Create an Artifact Registry Docker repository

```bash
gcloud artifacts repositories create hermes-images \
  --repository-format=docker \
  --location="${REGION}" \
  --description="Hermes Agent on AlloyDB Express container images" \
  --project="${PROJECT_ID}"
```

*(If `hermes-images` already exists in `${REGION}`, you can safely skip this command.)*

### 3. Build the container image with Cloud Build

`deploy/cloud-run/cloudbuild.yaml` uses `logging: CLOUD_LOGGING_ONLY` (so it works even in restricted enterprise projects without a legacy default Cloud Build GCS bucket) and installs Hermes Agent + `hermes-memory-alloydb[cloudrun]`:

```bash
export IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb:latest"

gcloud builds submit . \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --config=deploy/cloud-run/cloudbuild.yaml \
  --substitutions="_IMAGE_TAG=${IMAGE_TAG}"
```

This typically takes 2–4 minutes.

### 4. Resolve the immutable `@sha256` digest

Capture the exact cryptographic digest of the image you just built:

```bash
DIGEST="$(gcloud artifacts docker images describe "${IMAGE_TAG}" \
  --project="${PROJECT_ID}" \
  --format='value(image_summary.digest)')"

export IMAGE_DIGEST="${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb@${DIGEST}"
echo "Pinned image digest: ${IMAGE_DIGEST}"
```

<aside class="positive">
<strong>Why pin <code>@sha256</code>?</strong> <code>infra/terraform/variables.tf</code> enforces a regex validation requiring an immutable <code>@sha256:&lt;64-hex&gt;</code> digest so <code>terraform plan</code> always reflects the exact container binary you audited and built.
</aside>

---

## Create the Dedicated AlloyDB Express (PostgreSQL 18) Cluster
Duration: 04:00

Hermes is designed around a personal or single-project workspace. Rather than sharing one database across unrelated users with complex row-level security (RLS) policies, this architecture gives each deployment **its own dedicated AlloyDB Express (PostgreSQL 18) cluster** — physical isolation with **15-minute automatic pause** to $0 idle compute.

### 1. Provision the empty AlloyDB Express cluster (`POSTGRES_18` + PSC)

Run this single `v1beta` REST API call to create the cluster with `expressConfig.enabled: true` and `pscConfig.pscEnabled: true`. An ephemeral complex password is generated solely to satisfy the initial cluster creation API and immediately `unset` — your Cloud Run service authenticates exclusively via **AlloyDB IAM authentication** (`--auto-iam-authn`):

```bash
EPHEMERAL_PW="Aa1!$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)#9z"

curl -fsSL -X POST \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -H "X-Goog-User-Project: ${PROJECT_ID}" \
  -d "{
    \"databaseVersion\": \"POSTGRES_18\",
    \"expressConfig\": {\"enabled\": true},
    \"pscConfig\": {\"pscEnabled\": true},
    \"initialUser\": {\"password\": \"${EPHEMERAL_PW}\"}
  }" \
  "https://alloydb.googleapis.com/v1beta/projects/${PROJECT_ID}/locations/${REGION}/clusters?clusterId=${CLUSTER_ID}"

unset EPHEMERAL_PW
```

### 2. Wait for the cluster to reach `READY`

Poll the cluster status (usually takes 1–2 minutes):

```bash
gcloud alloydb clusters describe "${CLUSTER_ID}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --format="table(name.basename(),state,databaseVersion,pscConfig.pscEnabled)"
```

Wait until `STATE` displays `READY` before continuing to Step 6.

<aside class="positive">
<strong>Why create the empty cluster via REST before Terraform?</strong> Native <code>express_config</code> support in the Terraform <code>hashicorp/google-beta</code> provider was merged in PR #20239 (slated for <code>v8.13.0</code>). Until that provider version ships, <code>infra/terraform/main.tf</code> cleanly imports the cluster via a <code>data "google_alloydb_cluster"</code> lookup and manages the Zonal 1-CPU PSC primary instance, IAM database user, PSC endpoint, DNS, and Cloud Run service in pure HCL.
</aside>

---

## Audit and Apply the Minimal 13-Resource Terraform Blueprint
Duration: 07:00

Why should anyone trust a black-box deployment script? You shouldn't have to. Everything else in this stack lives in a single, pure-HCL file (`infra/terraform/main.tf`) with **13 resource blocks**, **zero `local-exec` shell hooks**, **zero third-party Terraform modules**, and **zero Secret Manager passwords**.

### 1. Create `terraform.tfvars`

Enter `infra/terraform` and generate `terraform.tfvars` using the environment variables you already exported:

```bash
cd infra/terraform

cat <<EOF > terraform.tfvars
project_id   = "${PROJECT_ID}"
region       = "${REGION}"
owner_email  = "${OWNER_EMAIL}"
image_digest = "${IMAGE_DIGEST}"
service_name = "${SERVICE_NAME}"
cluster_id   = "${CLUSTER_ID}"
EOF

cat terraform.tfvars
```

### 2. Initialize and audit `terraform plan`

```bash
terraform init
terraform plan
```

Before applying, audit the plan output against these security and scale-to-zero invariants:

* **1 dedicated runtime Service Account (`sa-hermes-alloydb`)** granted only `roles/alloydb.client`, `roles/alloydb.databaseUser`, and `roles/aiplatform.user`, plus `roles/aiplatform.user` on the AlloyDB service agent so in-database `public.embedding('text-embedding-005', ...)` works out of the box.
* **AlloyDB Express primary instance** (`ZONAL`, `cpu_count = 1`, PSC `allowed_consumer_projects` restricted to your project number, `alloydb.iam_authentication = on`, `google_ml_integration.enable_model_support = on`, `google_ml_integration.enable_ai_query_engine = on`).
* **Deterministic Private Service Connect plumbing**: internal IP (`google_compute_address`), PSC forwarding rule (`google_compute_forwarding_rule`), and private Cloud DNS A record for `<region>.alloydb-psc.goog.`.
* **Cloud Run Gen2 Service (`hermes-alloydb`)**:
  * `min_instance_count = 0`, `max_instance_count = 10`, `execution_environment = EXECUTION_ENVIRONMENT_GEN2`.
  * `cpu_idle = false` and `startup_cpu_boost = true` (keeps Hermes's WebSocket event loop responsive while a request or browser tab is open, while still scaling to zero when idle).
  * `iap_enabled = true` + `google_iap_web_cloud_run_service_iam_member.owner` granting `roles/iap.httpsResourceAccessor` **only** to `user:${OWNER_EMAIL}`.
  * `HERMES_ALLOYDB_APPLY_SCHEMA = "true"` and `HERMES_ALLOYDB_ENABLE_EMBEDDINGS = "true"` so the first boot idempotently applies `001_schema.sql` and populates `vector(768)` (`text-embedding-005`) embeddings on turn writes.
  * Startup and liveness probes hitting `GET /_iap_proxy/alive` (checks loopback TCP `:9120` only — **zero SQL queries** so AlloyDB Express auto-pauses cleanly after 15 minutes).
  * Sidecar `alloydb-auth-proxy` running with `--psc --auto-iam-authn --address=127.0.0.1 --port=5432`.

### 3. Apply the blueprint

```bash
terraform apply
```

Type `yes` when prompted. Provisioning the AlloyDB Express primary instance, PSC endpoint, private DNS, and Cloud Run service typically takes **4–6 minutes**.

### 4. Retrieve your IAP-protected Webapp URL

```bash
export SERVICE_URL="$(terraform output -raw service_url)"
echo "Hermes Webapp URL: ${SERVICE_URL}"
```

---

## Sign In via Google Cloud IAP SSO and Verify Hybrid Search
Duration: 06:00

### 1. Open the Hermes Webapp (zero passwords)

1. Open `${SERVICE_URL}` in your browser.
2. You are automatically redirected to **Google Sign-In** via Cloud Run IAP. Sign in with `${OWNER_EMAIL}`.
3. On the very first visit after a cold start, the container wakes AlloyDB Express (~15–20 seconds), idempotently creates the 6 PostgreSQL 18 tables, and opens the **Hermes Webapp directly — with no `admin` username and no second password prompt**.

<aside class="positive">
<strong>How does zero-password SSO work safely under the hood?</strong> On container boot, <code>deploy/docker/entrypoint.sh</code> mints a random 43-character ephemeral token (<code>$HERMES_HOME/webapp/session-token</code>, mode <code>0600</code>) and starts Hermes strictly on loopback <code>127.0.0.1:9120</code>. When your browser arrives via IAP, <code>iap_proxy.py</code> cryptographically verifies Google's ES256 <code>X-Goog-IAP-JWT-Assertion</code> against Google's JWK set and checks <code>HERMES_IAP_OWNER_EMAIL</code> (failing closed with HTTP <code>403</code> for anyone else), then injects a synchronous SHA-256-hashed <code>&lt;script&gt;</code> directly into Hermes's uncached HTML <code>&lt;head&gt;</code> that seeds the SPA's <code>sessionStorage</code> token in one request and upgrades seamlessly to authenticated WebSockets.
</aside>

### 2. Record durable facts in your first conversation

In the Hermes Webapp chat input, send a prompt containing concrete details (including a specific drink preference for a zero-keyword-overlap semantic test next):

```text
Remember these details for our Q3 launch (do NOT add them to MEMORY.md yet — just reply and confirm):
- Launch codename: Project Aurora-842
- Target region: us-west1 on AlloyDB Express PostgreSQL 18
- Monthly budget cap: $450
- Decision owner: Alex Rivera
- Morning fuel: oat milk cortado
```

Hermes responds using **Gemini 4 Neon on Vertex AI**, commits the verbatim turns immediately into `hermes_sessions` and `hermes_events`, and batch-computes in-database `vector(768)` embeddings via `public.embedding('text-embedding-005', ...)` in a separate non-blocking transaction.

### 3. Trigger and observe AlloyDB Express Hybrid Search (UI + Cloud Logging)

Click **New Chat** in the Hermes Webapp (so the previous chat is outside the active context window), then test three distinct retrieval paths:

1. **Zero-keyword-overlap semantic recall (`semantic` channel):**

```text
What is my preferred morning beverage? Search your AlloyDB ledger and report the channels_used, matched_channels, rrf_score, and semantic_distance from the tool result.
```

Expand the **`alloydb_search_events`** tool card in the Hermes Webapp UI: you will see `channels_used: ["fts", "trgm", "semantic"]` (or `["fts", "trgm", "bm25", "semantic"]` once `>= 2,000` rows activate BM25), `matched_channels: ["semantic"]`, and a `semantic_distance` score matching *"oat milk cortado"* with zero shared keywords!

2. **Typo-tolerant fuzzy + lexical recall (`trgm` + `fts` + `semantic` RRF):**

```text
Search my AlloyDB ledger for "Auroa-842" (intentional typo) and show the matched_channels and rrf_score.
```

3. **Read-only SQL analytics & write-blocking (`alloydb_sql_query`):**

```text
Use alloydb_sql_query to count rows in hermes_events grouped by role, plus how many rows have non-null embeddings. Then try calling alloydb_sql_query with: DELETE FROM hermes_events; and tell me the exact error returned.
```

You will see the read-only aggregate succeed while `DELETE FROM hermes_events` is immediately blocked by `sql_guard.py` (before touching PostgreSQL, backed by `SET LOCAL TRANSACTION READ ONLY`).

4. **Observe every AlloyDB tool call in Cloud Logging:**

```bash
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND textPayload:\"[alloydb-tool]\"" \
  --project="${PROJECT_ID}" \
  --limit=15 \
  --format="value(timestamp,textPayload)"
```

Look for structured `[alloydb-tool]` lines proving live execution:

```text
[alloydb-tool] alloydb_search_events query='morning beverage' channels=fts,trgm,semantic hits=2 elapsed_ms=148.3 fallbacks=1
[alloydb-tool] alloydb_sql_query rows=2 elapsed_ms=11.4
[alloydb-tool] alloydb_sql_query BLOCKED: Only SELECT or WITH read-only queries are permitted.
```

---

## Verify Durability Across Cold Restarts & Scale-to-Zero
Duration: 05:00

In the original Cloud Run Instances codelab, surviving a restart required mounting GCS FUSE and running a custom Python polling loop to copy `state.db` back and forth every 5 seconds. Let's prove that your AlloyDB Express deployment survives a **complete container wipe** with zero GCS FUSE.

### 1. Force a brand-new cold Cloud Run container

From Cloud Shell (back in the repository root or anywhere), update a harmless label on the Cloud Run service to roll out a fresh container instance with an empty `/tmp/hermes`:

```bash
gcloud run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --update-labels="codelab-restart=$(date +%s)"
```

### 2. Reload the Hermes Webapp

Refresh `${SERVICE_URL}` in your browser:

* You remain signed in via **Google Cloud IAP SSO** (zero password prompt even though the container generated a brand-new ephemeral per-boot loopback token).
* Open the left-hand **chat history sidebar**: your previous **Project Aurora** session and all its messages are intact and clickable!
* Ask Hermes in a **brand-new chat**:

```text
What was the monthly budget cap and decision owner for Project Aurora? Search AlloyDB Express to verify.
```

Hermes queries AlloyDB Express directly and returns `$450` and `Alex Rivera` from the canonical raw event ledger.

### 3. Inspect Cloud Logging boot hydration telemetry

Confirm in Cloud Logging that the cold container hydrated both your text config/skills and your disposable `/tmp/hermes/state.db` UI cache directly from AlloyDB Express, then closed all database connections:

```bash
gcloud logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND textPayload:\"hermes-alloydb\"" \
  --project="${PROJECT_ID}" \
  --limit=20 \
  --format="value(timestamp,textPayload)"
```

Look for these log lines from the fresh revision:

```text
[hermes-alloydb] INFO Verified AlloyDB Express schema (001_schema.sql).
[hermes-alloydb] INFO Hydrated ... text file(s) from AlloyDB Express into /tmp/hermes.
[hermes-alloydb] INFO Hydrated 1 session(s) and ... message(s) into local state.db UI cache.
```

Because `VIBE_DB_POOL_MIN=0`, `bootstrap_home.py` closes its pool immediately, and `/_iap_proxy/alive` never touches PostgreSQL, once you close your browser tab both Cloud Run and AlloyDB Express drop to **0 active connections** and pause cleanly to $0 idle compute after 15 minutes.

<aside class="positive">
<strong>Growing past 2,000 events or handling large media (&gt; 64 KB)?</strong><br/>
1. <strong>Cardinality-gated PG 18 accelerators:</strong> Once <code>hermes_events</code> reaches at least 2,000 rows, apply <code>src/hermes_memory_alloydb/sql/002_optional_scann_and_bm25.sql</code> (or run <code>hermes alloydb migrate --with-accelerators</code>) to enable AlloyDB's native <code>pg_textsearch</code> BM25 (<code>&lt;@&gt; ASC</code>), <code>rum</code>, and <code>alloydb_scann</code> SQ8 vector indexes.<br/>
2. <strong>Optional &gt; 64 KB media offload:</strong> By default, inline binary payloads larger than 64 KB are deterministically stubbed (<code>STUB_ONLY</code>) so you never need a GCS bucket. If you later want full binary storage for large PDFs or screenshots, rebuild with <code>_INSTALL_GCS_EXTRA=true</code> and set <code>HERMES_ALLOYDB_GCS_BUCKET</code> to upload via the GCS API and store only <code>gcs_uri</code> pointers in <code>hermes_media_objects</code>.
</aside>

---

## Clean Up
Duration: 03:00

To avoid ongoing storage charges (e.g., Artifact Registry images or AlloyDB Express storage), tear down all resources cleanly in three commands.

### 1. Destroy all Terraform-managed resources

From `infra/terraform`:

```bash
cd ~/hermes-on-alloydb-express/infra/terraform
terraform destroy
```

Type `yes` when prompted. This removes the Cloud Run service, IAP bindings, private Cloud DNS zone/record, PSC forwarding rule, internal IP, AlloyDB Express primary instance, IAM user, and runtime Service Account.

### 2. Delete the AlloyDB Express cluster

```bash
gcloud alloydb clusters delete "${CLUSTER_ID}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --quiet
```

### 3. Delete the Artifact Registry repository (optional)

```bash
gcloud artifacts repositories delete hermes-images \
  --location="${REGION}" \
  --project="${PROJECT_ID}" \
  --quiet
```

---

## Conclusion
Duration: 02:00

Congratulations! You deployed **Hermes Agent** on **Cloud Run Gen2** backed by **AlloyDB Express (PostgreSQL 18)**, **Google Cloud IAP Single Sign-On**, and **Gemini 4 Neon on Vertex AI**.

### What you learned

* **Zero-GCS-FUSE stateful agents on Cloud Run Gen2:** How to persist canonical transcripts, fail-closed API v2 checkpoints, and `<= 64 KB` config/skills in AlloyDB Express while rebuilding Hermes's disposable `/tmp/hermes/state.db` sidebar cache cleanly on cold boot.
* **True zero-password IAP SSO:** How to pair native Cloud Run IAP with in-container ES256 JWT verification (`iap_proxy.py`) and an ephemeral per-boot loopback token.
* **The Bitter Lesson for Agent Memory:** Why storing an append-only raw event ledger with zero LLM calls on write and giving Gemini 4 Neon direct hybrid search (`alloydb_search_events`) and read-only SQL (`alloydb_sql_query`) is lossless, cheaper, and scales with model capability.
* **Auditable scale-to-zero operations:** How to build digest-pinned containers from source, deploy with a minimal 13-resource Terraform blueprint, and keep idle database connections at zero so AlloyDB Express auto-pauses cleanly.

### Next steps

* **Use the standalone Python plugin locally:** Install the self-contained wheel (`pip install .`, requiring only `psycopg[binary]` + `psycopg-pool`) in any local Hermes Agent environment via `hermes config set memory.provider alloydb`.
* **Customize your agent's persona & skills:** Edit `SOUL.md`, `MEMORY.md`, or add custom skills in the Hermes Webapp — they automatically flush to `hermes_agent_files` on shutdown and hydrate on every cold start.
* **Explore the repository:** Review [`README.md`](https://github.com/edemir/hermes-on-alloydb-express/blob/main/README.md), [`infra/terraform/main.tf`](https://github.com/edemir/hermes-on-alloydb-express/blob/main/infra/terraform/main.tf), and [`src/hermes_memory_alloydb/`](https://github.com/edemir/hermes-on-alloydb-express/tree/main/src/hermes_memory_alloydb).
