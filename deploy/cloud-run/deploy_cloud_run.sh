#!/usr/bin/env bash
set -euo pipefail

# Build a digest-pinned Hermes + AlloyDB Express image via Cloud Build,
# execute VPC-private Cloud Run Jobs (admin schema migrate + live PG 18 smoke test),
# and deploy Cloud Run Gen2 Service behind native Cloud Run IAP SSO (zero GCS FUSE,
# zero second password prompt).
#
# Required env vars:
#   PROJECT_ID        — GCP / Argolis project ID
#   REGION            — AlloyDB Express supported GCP region (e.g. us-west1)
#   IAP_MEMBER        — Owner principal granted IAP + Cloud Run invoker (e.g. user:you@your-domain)
#
# Optional env vars:
#   VPC_NETWORK        — VPC network name (default: hermes-vpc)
#   VPC_SUBNET         — VPC subnet name (default: hermes-subnet)
#   CLUSTER_ID         — AlloyDB Express cluster ID (default: hermes-express)
#   ADMIN_SA_EMAIL     — Admin migration SA email (default: sa-hermes-admin@${PROJECT_ID}.iam.gserviceaccount.com)
#   RUNTIME_SA_EMAIL   — Runtime SA email (default: sa-hermes-runtime@${PROJECT_ID}.iam.gserviceaccount.com)
#   SERVICE_NAME       — Cloud Run service name (default: hermes-alloydb)
#   AR_REPO            — Artifact Registry repo name (default: hermes-images)
#   IAP_OWNER_EMAIL    — Email(s) verified inside IAP JWT (defaults to IAP_MEMBER with `user:` stripped)
#   GCS_MEDIA_BUCKET   — Optional GCS bucket for >64 KB media offload (default: "")
#   HERMES_BASE_IMAGE  — Upstream Hermes base image (default: nousresearch/hermes-agent:latest)
#   RESET_SCHEMA       — Set to "true" to drop & recreate hermes_* tables during migrate (default: "false")
#   SKIP_SMOKE_TEST    — Set to "true" to skip live smoke test job (default: "false")

: "${PROJECT_ID:?Set PROJECT_ID}"
: "${REGION:?Set REGION}"
: "${IAP_MEMBER:?Set IAP_MEMBER (e.g. user:you@your-argolis-domain)}"

VPC_NETWORK="${VPC_NETWORK:-hermes-vpc}"
VPC_SUBNET="${VPC_SUBNET:-hermes-subnet}"
CLUSTER_ID="${CLUSTER_ID:-hermes-express}"
ADMIN_SA_EMAIL="${ADMIN_SA_EMAIL:-sa-hermes-admin@${PROJECT_ID}.iam.gserviceaccount.com}"
RUNTIME_SA_EMAIL="${RUNTIME_SA_EMAIL:-sa-hermes-runtime@${PROJECT_ID}.iam.gserviceaccount.com}"
SERVICE_NAME="${SERVICE_NAME:-hermes-alloydb}"
MIGRATE_JOB_NAME="${SERVICE_NAME}-migrate"
SMOKE_JOB_NAME="${SERVICE_NAME}-smoke"
AR_REPO="${AR_REPO:-hermes-images}"
IAP_OWNER_EMAIL="${IAP_OWNER_EMAIL:-${IAP_MEMBER#user:}}"
GCS_MEDIA_BUCKET="${GCS_MEDIA_BUCKET:-}"
HERMES_BASE_IMAGE="${HERMES_BASE_IMAGE:-nousresearch/hermes-agent:latest}"
RESET_SCHEMA="${RESET_SCHEMA:-false}"
SKIP_SMOKE_TEST="${SKIP_SMOKE_TEST:-false}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:latest"

echo "==> 1. Ensuring Artifact Registry repository (${AR_REPO}) exists..."
if ! gcloud artifacts repositories describe "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --project="${PROJECT_ID}"
fi

echo "==> 2. Building container image via Cloud Build (CLOUD_LOGGING_ONLY)..."
INSTALL_GCS_EXTRA="false"
if [[ -n "${GCS_MEDIA_BUCKET}" ]]; then
  INSTALL_GCS_EXTRA="true"
fi

gcloud builds submit "${REPO_ROOT}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --config="${REPO_ROOT}/deploy/cloud-run/cloudbuild.yaml" \
  --substitutions="_IMAGE_TAG=${IMAGE_TAG},_HERMES_BASE_IMAGE=${HERMES_BASE_IMAGE},_INSTALL_GCS_EXTRA=${INSTALL_GCS_EXTRA}"

echo "==> 3. Resolving immutable @sha256 digest..."
DIGEST="$(gcloud artifacts docker images describe "${IMAGE_TAG}" --project="${PROJECT_ID}" --format='value(image_summary.digest)')"
HERMES_IMAGE_DIGEST="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}@${DIGEST}"
echo "Pinned image: ${HERMES_IMAGE_DIGEST}"

DB_ADMIN_ROLE="${ADMIN_SA_EMAIL%.gserviceaccount.com}"
DB_ADMIN_ROLE_URLENC="${DB_ADMIN_ROLE//@/%40}"
DB_RUNTIME_ROLE="${RUNTIME_SA_EMAIL%.gserviceaccount.com}"
DB_RUNTIME_ROLE_URLENC="${DB_RUNTIME_ROLE//@/%40}"

TMP_DIR="$(mktemp -d /tmp/hermes-cr.XXXXXX)"
trap 'rm -rf "${TMP_DIR}"' EXIT

render_tmpl() {
  python3 -c '
import os, re, sys
txt = open(sys.argv[1]).read()
out = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), m.group(0)), txt)
open(sys.argv[2], "w").write(out)
' "$1" "$2"
}

export SERVICE_NAME MIGRATE_JOB_NAME SMOKE_JOB_NAME PROJECT_ID REGION \
       VPC_NETWORK VPC_SUBNET CLUSTER_ID ADMIN_SA_EMAIL RUNTIME_SA_EMAIL \
       DB_ADMIN_ROLE_URLENC DB_RUNTIME_ROLE DB_RUNTIME_ROLE_URLENC \
       HERMES_IMAGE_DIGEST IAP_OWNER_EMAIL GCS_MEDIA_BUCKET RESET_SCHEMA

echo "==> 4. Deploying & executing VPC admin migration Cloud Run Job (${MIGRATE_JOB_NAME})..."
render_tmpl "${REPO_ROOT}/deploy/cloud-run/job-migrate.yaml" "${TMP_DIR}/job-migrate.yaml"
gcloud run jobs replace "${TMP_DIR}/job-migrate.yaml" \
  --region="${REGION}" \
  --project="${PROJECT_ID}"
gcloud run jobs execute "${MIGRATE_JOB_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --wait

if [[ "${SKIP_SMOKE_TEST}" != "true" ]]; then
  echo "==> 5. Deploying & executing live PG 18 smoke test Cloud Run Job (${SMOKE_JOB_NAME})..."
  render_tmpl "${REPO_ROOT}/deploy/cloud-run/job-smoke.yaml" "${TMP_DIR}/job-smoke.yaml"
  gcloud run jobs replace "${TMP_DIR}/job-smoke.yaml" \
    --region="${REGION}" \
    --project="${PROJECT_ID}"
  gcloud run jobs execute "${SMOKE_JOB_NAME}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --wait
fi

echo "==> 6. Deploying digest-pinned Cloud Run Gen2 Service (${SERVICE_NAME}) behind native IAP SSO..."
render_tmpl "${REPO_ROOT}/deploy/cloud-run/service.yaml" "${TMP_DIR}/service.yaml"
gcloud run services replace "${TMP_DIR}/service.yaml" \
  --region="${REGION}" \
  --project="${PROJECT_ID}"

gcloud run services update "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --iap \
  --quiet >/dev/null

echo "==> 7. Configuring Cloud Run IAP + Invoker IAM bindings..."
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
IAP_SA="service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com"

gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${IAP_SA}" \
  --role="roles/run.invoker" >/dev/null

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

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(status.url)')"
cat <<EOF

Deployment complete!
  Service URL (IAP SSO) : ${SERVICE_URL}
  Authorized IAP Owner  : ${IAP_OWNER_EMAIL}
  Auth Mode             : Google Cloud IAP Single Sign-On (zero second password prompt)
EOF
