#!/usr/bin/env bash
set -euo pipefail

# Build a digest-pinned Hermes + AlloyDB Express container image and deploy to
# Cloud Run Gen2 behind IAP (zero GCS FUSE, scale-to-zero AlloyDB Express).
#
# Required env vars:
#   PROJECT_ID        — GCP project ID
#   REGION            — GCP region (e.g. us-central1)
#   VPC_NETWORK       — VPC network name
#   VPC_SUBNET        — VPC subnet name
#   CLUSTER_ID        — AlloyDB Express cluster ID (e.g. hermes-express)
#   RUNTIME_SA_EMAIL  — Runtime Service Account email
#
# Optional env vars:
#   SERVICE_NAME      — Cloud Run service name (default: hermes-alloydb)
#   AR_REPO           — Artifact Registry repo name (default: hermes-images)
#   TENANT_PROFILE    — RLS tenant profile namespace (default: default)
#   GCS_MEDIA_BUCKET  — Optional GCS bucket for >64 KB media offload (default: "")
#   IAP_MEMBER        — Principal granted Cloud Run invoker + IAP access (e.g. user:you@company.com)

: "${PROJECT_ID:?Set PROJECT_ID}"
: "${REGION:?Set REGION}"
: "${VPC_NETWORK:?Set VPC_NETWORK}"
: "${VPC_SUBNET:?Set VPC_SUBNET}"
: "${CLUSTER_ID:?Set CLUSTER_ID}"
: "${RUNTIME_SA_EMAIL:?Set RUNTIME_SA_EMAIL}"

SERVICE_NAME="${SERVICE_NAME:-hermes-alloydb}"
AR_REPO="${AR_REPO:-hermes-images}"
TENANT_PROFILE="${TENANT_PROFILE:-default}"
GCS_MEDIA_BUCKET="${GCS_MEDIA_BUCKET:-}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:latest"

echo "==> 1. Ensuring Artifact Registry repository (${AR_REPO}) exists..."
if ! gcloud artifacts repositories describe "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --project="${PROJECT_ID}"
fi

echo "==> 2. Building container image via Cloud Build..."
INSTALL_GCS_EXTRA="false"
if [[ -n "${GCS_MEDIA_BUCKET}" ]]; then
  INSTALL_GCS_EXTRA="true"
fi

gcloud builds submit "${REPO_ROOT}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --tag="${IMAGE_TAG}" \
  --file="${REPO_ROOT}/deploy/docker/Dockerfile" \
  --build-arg="INSTALL_GCS_EXTRA=${INSTALL_GCS_EXTRA}"

echo "==> 3. Resolving immutable @sha256 digest..."
DIGEST="$(gcloud artifacts docker images describe "${IMAGE_TAG}" --project="${PROJECT_ID}" --format='value(image_summary.digest)')"
HERMES_IMAGE_DIGEST="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}@${DIGEST}"
echo "Pinned image: ${HERMES_IMAGE_DIGEST}"

DB_RUNTIME_ROLE="${RUNTIME_SA_EMAIL%.gserviceaccount.com}"
DB_RUNTIME_ROLE_URLENC="${DB_RUNTIME_ROLE//@/%40}"

RENDERED_YAML="$(mktemp /tmp/hermes-service.XXXXXX.yaml)"
trap 'rm -f "${RENDERED_YAML}"' EXIT

export SERVICE_NAME PROJECT_ID REGION VPC_NETWORK VPC_SUBNET CLUSTER_ID \
       RUNTIME_SA_EMAIL DB_RUNTIME_ROLE_URLENC HERMES_IMAGE_DIGEST \
       TENANT_PROFILE GCS_MEDIA_BUCKET

envsubst < "${REPO_ROOT}/deploy/cloud-run/service.yaml" > "${RENDERED_YAML}"

echo "==> 4. Deploying digest-pinned Cloud Run service (${SERVICE_NAME})..."
gcloud run services replace "${RENDERED_YAML}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}"

if [[ -n "${IAP_MEMBER:-}" ]]; then
  echo "==> 5. Granting Cloud Run invoker + IAP access to ${IAP_MEMBER}..."
  gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --member="${IAP_MEMBER}" \
    --role="roles/run.invoker" >/dev/null
  gcloud iap web add-iam-policy-binding \
    --resource-type=cloud-run \
    --service="${SERVICE_NAME}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --member="${IAP_MEMBER}" \
    --role="roles/iap.httpsResourceAccessor" >/dev/null
fi

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(status.url)')"
echo "Deployed Hermes Agent on Cloud Run + AlloyDB Express: ${SERVICE_URL}"
