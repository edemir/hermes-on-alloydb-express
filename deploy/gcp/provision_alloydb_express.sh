#!/usr/bin/env bash
set -euo pipefail

# Provision a passwordless, IAM-authenticated AlloyDB Express (PostgreSQL 18)
# cluster + Zonal PSC primary instance + runtime Service Account for Hermes Agent.
#
# Zero GCS buckets are created unless GCS_MEDIA_BUCKET is explicitly set.
#
# Required env vars:
#   PROJECT_ID   — Target Google Cloud project ID
#   REGION       — GCP region (e.g. us-central1)
#   VPC_NETWORK  — VPC network name (e.g. default or vibe-vpc)
#
# Optional env vars:
#   CLUSTER_ID       — AlloyDB Express cluster ID (default: hermes-express)
#   RUNTIME_SA_ID    — Cloud Run runtime Service Account ID (default: sa-hermes-runtime)
#   GCS_MEDIA_BUCKET — Optional GCS bucket for >64 KB media offload (default: unset / zero-GCS)

: "${PROJECT_ID:?Set PROJECT_ID}"
: "${REGION:?Set REGION (e.g. us-central1)}"
: "${VPC_NETWORK:?Set VPC_NETWORK}"

CLUSTER_ID="${CLUSTER_ID:-hermes-express}"
RUNTIME_SA_ID="${RUNTIME_SA_ID:-sa-hermes-runtime}"
RUNTIME_SA_EMAIL="${RUNTIME_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
DB_RUNTIME_ROLE="${RUNTIME_SA_ID}@${PROJECT_ID}.iam"

echo "==> 1. Enabling required Google Cloud APIs in ${PROJECT_ID}..."
gcloud services enable \
  alloydb.googleapis.com \
  run.googleapis.com \
  aiplatform.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  servicenetworking.googleapis.com \
  --project="${PROJECT_ID}"

echo "==> 2. Creating dedicated Hermes runtime Service Account (${RUNTIME_SA_EMAIL})..."
if ! gcloud iam service-accounts describe "${RUNTIME_SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${RUNTIME_SA_ID}" \
    --display-name="Hermes Agent AlloyDB Express Runtime" \
    --project="${PROJECT_ID}"
fi

# Grant minimal IAM roles: AlloyDB client + Vertex AI (Gemini 4 Neon) + Secret Manager accessor
for role in \
  roles/alloydb.client \
  roles/alloydb.databaseUser \
  roles/aiplatform.user \
  roles/secretmanager.secretAccessor; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null
done

if [[ -n "${GCS_MEDIA_BUCKET:-}" ]]; then
  echo "==> 2b. Optional GCS media bucket configured (${GCS_MEDIA_BUCKET}); granting scoped objectAdmin..."
  gcloud storage buckets add-iam-policy-binding "gs://${GCS_MEDIA_BUCKET}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="roles/storage.objectAdmin" \
    --quiet >/dev/null
else
  echo "==> 2b. Zero-GCS mode active (GCS_MEDIA_BUCKET unset; skipping GCS IAM)."
fi

echo "==> 3. Creating passwordless IAM-only AlloyDB Express (POSTGRES_18) cluster (${CLUSTER_ID})..."
# Note: `gcloud beta alloydb clusters create` enforces a client-side --password check;
# create passwordless Express clusters via the v1beta REST endpoint.
ACCESS_TOKEN="$(gcloud auth print-access-token)"
if ! gcloud beta alloydb clusters describe "${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  curl -fsSL -X POST \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    -H "X-Goog-User-Project: ${PROJECT_ID}" \
    -d '{"databaseVersion":"POSTGRES_18","expressConfig":{"enabled":true}}' \
    "https://alloydb.googleapis.com/v1beta/projects/${PROJECT_ID}/locations/${REGION}/clusters?clusterId=${CLUSTER_ID}"
  echo ""
  echo "Waiting for cluster ${CLUSTER_ID} to become READY..."
  for _ in $(seq 1 60); do
    STATE="$(gcloud beta alloydb clusters describe "${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(state)' 2>/dev/null || true)"
    if [[ "${STATE}" == "READY" ]]; then
      break
    fi
    sleep 10
  done
fi

echo "==> 4. Creating Zonal 1-CPU PSC primary instance..."
if ! gcloud beta alloydb instances describe primary --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud beta alloydb instances create primary \
    --cluster="${CLUSTER_ID}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --instance-type=PRIMARY \
    --availability-type=ZONAL \
    --cpu-count=1 \
    --allowed-psc-projects="${PROJECT_ID}" \
    --psc-auto-connections="project=${PROJECT_ID},network=projects/${PROJECT_ID}/global/networks/${VPC_NETWORK}" \
    --enable-psc-auto-connection-policy \
    --enable-psc-auto-dns \
    --database-flags="alloydb.iam_authentication=on,google_ml_integration.enable_model_support=on,google_ml_integration.enable_ai_query_engine=on"
fi

echo "==> 5. Registering IAM database user (${DB_RUNTIME_ROLE})..."
if ! gcloud beta alloydb users describe "${DB_RUNTIME_ROLE}" --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud beta alloydb users create "${DB_RUNTIME_ROLE}" \
    --cluster="${CLUSTER_ID}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --type=IAM_BASED
fi

cat <<EOF

Provisioning complete!
Next steps:
  1. Cap the runtime role below AlloyDB Express's 200 max_connections limit:
       ALTER ROLE "${DB_RUNTIME_ROLE}" CONNECTION LIMIT 120;
  2. Apply sql/001_schema.sql (and sql/002_optional_scann_and_bm25.sql once >= 2,000 events).
  3. Deploy Cloud Run using deploy/cloud-run/deploy_cloud_run.sh with:
       CLUSTER_ID=${CLUSTER_ID}
       RUNTIME_SA_EMAIL=${RUNTIME_SA_EMAIL}
EOF
