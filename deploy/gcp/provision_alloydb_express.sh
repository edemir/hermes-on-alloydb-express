#!/usr/bin/env bash
set -euo pipefail

# Provision an Argolis-ready, passwordless IAM AlloyDB Express (PostgreSQL 18)
# cluster + Zonal PSC primary instance + VPC/subnet (if absent) + IAP identity
# + separate admin & runtime Service Accounts + Webapp auth secret.
#
# Zero GCS buckets are created unless GCS_MEDIA_BUCKET is explicitly set.
#
# Required env vars:
#   PROJECT_ID   — Target Google Cloud / Argolis project ID
#   REGION       — GCP region (e.g. us-central1)
#
# Optional env vars:
#   VPC_NETWORK       — VPC network name (default: hermes-vpc; created if absent)
#   VPC_SUBNET        — VPC subnet name (default: hermes-subnet; created if absent)
#   VPC_SUBNET_RANGE  — CIDR for newly created subnet (default: 10.20.0.0/24)
#   CLUSTER_ID        — AlloyDB Express cluster ID (default: hermes-express)
#   ADMIN_SA_ID       — Migration job admin SA ID (default: sa-hermes-admin)
#   RUNTIME_SA_ID     — Cloud Run runtime SA ID (default: sa-hermes-runtime)
#   WEBAPP_AUTH_SECRET — Secret Manager secret for Hermes non-loopback gate (default: hermes-webapp-auth)
#   GCS_MEDIA_BUCKET  — Optional GCS bucket for >64 KB media offload (default: unset / zero-GCS)

: "${PROJECT_ID:?Set PROJECT_ID}"
: "${REGION:?Set REGION (e.g. us-central1)}"

VPC_NETWORK="${VPC_NETWORK:-hermes-vpc}"
VPC_SUBNET="${VPC_SUBNET:-hermes-subnet}"
VPC_SUBNET_RANGE="${VPC_SUBNET_RANGE:-10.20.0.0/24}"
CLUSTER_ID="${CLUSTER_ID:-hermes-express}"
ADMIN_SA_ID="${ADMIN_SA_ID:-sa-hermes-admin}"
RUNTIME_SA_ID="${RUNTIME_SA_ID:-sa-hermes-runtime}"
WEBAPP_AUTH_SECRET="${WEBAPP_AUTH_SECRET:-hermes-webapp-auth}"

ADMIN_SA_EMAIL="${ADMIN_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
RUNTIME_SA_EMAIL="${RUNTIME_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
DB_ADMIN_ROLE="${ADMIN_SA_ID}@${PROJECT_ID}.iam"
DB_RUNTIME_ROLE="${RUNTIME_SA_ID}@${PROJECT_ID}.iam"

echo "==> 1. Enabling required Google Cloud APIs in ${PROJECT_ID}..."
gcloud services enable \
  compute.googleapis.com \
  networkconnectivity.googleapis.com \
  servicenetworking.googleapis.com \
  alloydb.googleapis.com \
  run.googleapis.com \
  iap.googleapis.com \
  aiplatform.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}"

echo "==> 2. Ensuring Cloud IAP service identity exists..."
gcloud beta services identity create --service=iap.googleapis.com --project="${PROJECT_ID}" >/dev/null 2>&1 || true

echo "==> 3. Ensuring VPC (${VPC_NETWORK}) and subnet (${VPC_SUBNET}) exist (Argolis-safe)..."
if ! gcloud compute networks describe "${VPC_NETWORK}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute networks create "${VPC_NETWORK}" \
    --subnet-mode=custom \
    --project="${PROJECT_ID}"
fi

if ! gcloud compute networks subnets describe "${VPC_SUBNET}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute networks subnets create "${VPC_SUBNET}" \
    --network="${VPC_NETWORK}" \
    --region="${REGION}" \
    --range="${VPC_SUBNET_RANGE}" \
    --enable-private-ip-google-access \
    --project="${PROJECT_ID}"
fi

echo "==> 4. Creating dedicated admin (${ADMIN_SA_EMAIL}) and runtime (${RUNTIME_SA_EMAIL}) Service Accounts..."
for sa_id in "${ADMIN_SA_ID}" "${RUNTIME_SA_ID}"; do
  sa_email="${sa_id}@${PROJECT_ID}.iam.gserviceaccount.com"
  if ! gcloud iam service-accounts describe "${sa_email}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud iam service-accounts create "${sa_id}" \
      --display-name="Hermes AlloyDB Express (${sa_id})" \
      --project="${PROJECT_ID}"
  fi
done

for role in roles/alloydb.client roles/alloydb.databaseUser; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${ADMIN_SA_EMAIL}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null
done

for role in roles/alloydb.client roles/alloydb.databaseUser roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null
done

echo "==> 5. Creating Secret Manager secret (${WEBAPP_AUTH_SECRET}) for Hermes non-loopback auth gate..."
if ! gcloud secrets describe "${WEBAPP_AUTH_SECRET}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud secrets create "${WEBAPP_AUTH_SECRET}" \
    --replication-policy=automatic \
    --project="${PROJECT_ID}"
  openssl rand -base64 24 | tr -d '\n' | gcloud secrets versions add "${WEBAPP_AUTH_SECRET}" \
    --data-file=- \
    --project="${PROJECT_ID}" >/dev/null
fi

gcloud secrets add-iam-policy-binding "${WEBAPP_AUTH_SECRET}" \
  --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
  --role="roles/secretmanager.secretAccessor" \
  --project="${PROJECT_ID}" \
  --quiet >/dev/null

if [[ -n "${GCS_MEDIA_BUCKET:-}" ]]; then
  echo "==> 5b. Optional GCS media bucket configured (${GCS_MEDIA_BUCKET}); granting scoped objectAdmin..."
  gcloud storage buckets add-iam-policy-binding "gs://${GCS_MEDIA_BUCKET}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="roles/storage.objectAdmin" \
    --quiet >/dev/null
else
  echo "==> 5b. Zero-GCS mode active (GCS_MEDIA_BUCKET unset; skipping GCS IAM)."
fi

echo "==> 6. Creating passwordless IAM-only AlloyDB Express (POSTGRES_18) cluster (${CLUSTER_ID})..."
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

echo "==> 7. Creating Zonal 1-CPU PSC primary instance..."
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

echo "==> 8. Registering AlloyDB IAM users (admin superuser + least-privilege runtime)..."
if ! gcloud beta alloydb users describe "${DB_ADMIN_ROLE}" --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud beta alloydb users create "${DB_ADMIN_ROLE}" \
    --cluster="${CLUSTER_ID}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --type=IAM_BASED \
    --superuser=true
fi

if ! gcloud beta alloydb users describe "${DB_RUNTIME_ROLE}" --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud beta alloydb users create "${DB_RUNTIME_ROLE}" \
    --cluster="${CLUSTER_ID}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --type=IAM_BASED
fi

cat <<EOF

Provisioning complete!
Next step — build, migrate, smoke-test, and deploy behind Cloud Run IAP:
  export PROJECT_ID="${PROJECT_ID}"
  export REGION="${REGION}"
  export VPC_NETWORK="${VPC_NETWORK}"
  export VPC_SUBNET="${VPC_SUBNET}"
  export CLUSTER_ID="${CLUSTER_ID}"
  export ADMIN_SA_EMAIL="${ADMIN_SA_EMAIL}"
  export RUNTIME_SA_EMAIL="${RUNTIME_SA_EMAIL}"
  export IAP_MEMBER="user:<you@your-argolis-domain>"
  ./deploy/cloud-run/deploy_cloud_run.sh
EOF
