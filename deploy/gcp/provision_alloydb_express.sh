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
  dns.googleapis.com \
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

ACCESS_TOKEN="${CLOUDSDK_AUTH_ACCESS_TOKEN:-$(gcloud auth print-access-token)}"

echo "==> 2. Ensuring Cloud IAP service identity exists..."
curl -fsSL -X POST \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "X-Goog-User-Project: ${PROJECT_ID}" \
  "https://serviceusage.googleapis.com/v1beta1/projects/${PROJECT_ID}/services/iap.googleapis.com:generateServiceIdentity" >/dev/null 2>&1 || true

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
else
  gcloud compute networks subnets update "${VPC_SUBNET}" \
    --region="${REGION}" \
    --enable-private-ip-google-access \
    --project="${PROJECT_ID}" >/dev/null 2>&1 || true
fi

echo "==> 4. Creating dedicated admin (${ADMIN_SA_EMAIL}) and runtime (${RUNTIME_SA_EMAIL}) Service Accounts..."
SA_CREATED=0
for sa_id in "${ADMIN_SA_ID}" "${RUNTIME_SA_ID}"; do
  sa_email="${sa_id}@${PROJECT_ID}.iam.gserviceaccount.com"
  if ! gcloud iam service-accounts describe "${sa_email}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud iam service-accounts create "${sa_id}" \
      --display-name="Hermes AlloyDB Express (${sa_id})" \
      --project="${PROJECT_ID}"
    SA_CREATED=1
  fi
done

if [[ "${SA_CREATED}" == "1" ]]; then
  echo "Waiting 10s for new Service Account IAM propagation..."
  sleep 10
fi

bind_project_role() {
  local member="$1"
  local role="$2"
  for attempt in 1 2 3 4 5; do
    if gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="${member}" \
      --role="${role}" \
      --condition=None \
      --quiet >/dev/null 2>&1; then
      return 0
    fi
    sleep $((attempt * 3))
  done
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${member}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null
}

for role in roles/alloydb.client roles/alloydb.databaseUser; do
  bind_project_role "serviceAccount:${ADMIN_SA_EMAIL}" "${role}"
done

for role in roles/alloydb.client roles/alloydb.databaseUser roles/aiplatform.user; do
  bind_project_role "serviceAccount:${RUNTIME_SA_EMAIL}" "${role}"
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

echo "==> 6. Creating IAM-only AlloyDB Express (POSTGRES_18, PSC) cluster (${CLUSTER_ID})..."
if ! gcloud alloydb clusters describe "${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  # Random unused bootstrap password meeting complexity rules (upper, lower, digit, symbol);
  # all runtime access uses IAM database authentication.
  EPHEMERAL_PW="Aa1!$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)#9z"
  OP_JSON="$(curl -fsSL -X POST \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" \
    -H "Content-Type: application/json" \
    -H "X-Goog-User-Project: ${PROJECT_ID}" \
    -d "{\"databaseVersion\":\"POSTGRES_18\",\"expressConfig\":{\"enabled\":true},\"pscConfig\":{\"pscEnabled\":true},\"initialUser\":{\"password\":\"${EPHEMERAL_PW}\"}}" \
    "https://alloydb.googleapis.com/v1beta/projects/${PROJECT_ID}/locations/${REGION}/clusters?clusterId=${CLUSTER_ID}")"
  unset EPHEMERAL_PW
  OP_NAME="$(printf '%s' "${OP_JSON}" | python3 -c "import json,sys; print(json.load(sys.stdin).get('name',''))")"
  echo "Cluster creation LRO: ${OP_NAME}"
  for _ in $(seq 1 90); do
    OP_POLL="$(curl -fsSL \
      -H "Authorization: Bearer ${ACCESS_TOKEN}" \
      -H "X-Goog-User-Project: ${PROJECT_ID}" \
      "https://alloydb.googleapis.com/v1beta/${OP_NAME}")"
    OP_STATUS="$(printf '%s' "${OP_POLL}" | python3 -c "
import json, sys
d = json.load(sys.stdin)
if not d.get('done'):
    print('RUNNING')
elif 'error' in d:
    print('ERROR:' + json.dumps(d['error']))
else:
    print('DONE')
")"
    if [[ "${OP_STATUS}" == "DONE" ]]; then
      echo "Cluster ${CLUSTER_ID} created successfully."
      break
    elif [[ "${OP_STATUS}" == ERROR:* ]]; then
      echo "ERROR: AlloyDB Express cluster creation failed: ${OP_STATUS#ERROR:}" >&2
      exit 1
    fi
    sleep 5
  done
fi

echo "==> 7. Creating Zonal 1-CPU PSC primary instance..."
if ! gcloud alloydb instances describe primary --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud alloydb instances create primary \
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

echo "==> 7b. Wiring deterministic PSC endpoint forwarding rule + private Cloud DNS..."
SA_LINK="$(gcloud alloydb instances describe primary --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(pscInstanceConfig.serviceAttachmentLink)')"
PSC_DNS="$(gcloud alloydb instances describe primary --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(pscInstanceConfig.pscDnsName)')"
PSC_IP_NAME="${CLUSTER_ID}-psc-ip"
PSC_EP_NAME="${CLUSTER_ID}-psc-ep"

if ! gcloud compute addresses describe "${PSC_IP_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute addresses create "${PSC_IP_NAME}" \
    --region="${REGION}" \
    --subnet="${VPC_SUBNET}" \
    --purpose=GCE_ENDPOINT \
    --project="${PROJECT_ID}"
fi
PSC_IP="$(gcloud compute addresses describe "${PSC_IP_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(address)')"

if ! gcloud compute forwarding-rules describe "${PSC_EP_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud compute forwarding-rules create "${PSC_EP_NAME}" \
    --region="${REGION}" \
    --network="${VPC_NETWORK}" \
    --address="${PSC_IP_NAME}" \
    --target-service-attachment="${SA_LINK}" \
    --project="${PROJECT_ID}"
fi

DNS_ZONE="hermes-alloydb-psc-${REGION}"
DNS_DOMAIN="${REGION}.alloydb-psc.goog."
if ! gcloud dns managed-zones describe "${DNS_ZONE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud dns managed-zones create "${DNS_ZONE}" \
    --description="Private DNS for AlloyDB Express PSC in ${REGION}" \
    --dns-name="${DNS_DOMAIN}" \
    --visibility=private \
    --networks="${VPC_NETWORK}" \
    --project="${PROJECT_ID}"
fi

if ! gcloud dns record-sets describe "${PSC_DNS}" --type=A --zone="${DNS_ZONE}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud dns record-sets create "${PSC_DNS}" \
    --type=A \
    --ttl=60 \
    --rrdatas="${PSC_IP}" \
    --zone="${DNS_ZONE}" \
    --project="${PROJECT_ID}"
fi

echo "==> 8. Registering AlloyDB IAM users (admin superuser + least-privilege runtime)..."
if ! gcloud alloydb users describe "${DB_ADMIN_ROLE}" --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud alloydb users create "${DB_ADMIN_ROLE}" \
    --cluster="${CLUSTER_ID}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --type=IAM_BASED \
    --superuser=true
fi

if ! gcloud alloydb users describe "${DB_RUNTIME_ROLE}" --cluster="${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud alloydb users create "${DB_RUNTIME_ROLE}" \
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
