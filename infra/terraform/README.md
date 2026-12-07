# Minimal Auditable Terraform Blueprint — Hermes on AlloyDB Express

**12 resource blocks, zero `local-exec` hooks, zero third-party registries, zero manual migration step.**
Build the container from source in your own project, audit everything with `terraform plan`, run `terraform apply`, and open the printed URL.

## Prerequisites

- A GCP project inside a Google Cloud Organization (required for native Cloud Run IAP).
- Existing VPC + subnet with Private Google Access enabled (`default` / `default` works out of the box).
- `gcloud` and `terraform >= 1.6` (or Google Cloud Shell).

## 1. Build From Source & Create the Empty AlloyDB Express Cluster

```bash
export PROJECT_ID="my-gcp-project"
export REGION="us-west1"
export CLUSTER_ID="hermes-express"
export IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb:latest"

# 1a. Build container from source into your own Artifact Registry
gcloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com alloydb.googleapis.com --project="${PROJECT_ID}"

gcloud artifacts repositories create hermes-images \
  --repository-format=docker \
  --location="${REGION}" \
  --project="${PROJECT_ID}"

gcloud builds submit . \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --config=deploy/cloud-run/cloudbuild.yaml \
  --substitutions="_IMAGE_TAG=${IMAGE_TAG}"

DIGEST="$(gcloud artifacts docker images describe "${IMAGE_TAG}" --project="${PROJECT_ID}" --format='value(image_summary.digest)')"
echo "image_digest = \"${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb@${DIGEST}\""

# 1b. Create the empty AlloyDB Express (POSTGRES_18, PSC) cluster
#     (Needed until hashicorp/google-beta >= 8.13.0 publishes express_config from PR #20239.)
EPHEMERAL_PW="Aa1!$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)#9z"
curl -fsSL -X POST \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -H "X-Goog-User-Project: ${PROJECT_ID}" \
  -d "{\"databaseVersion\":\"POSTGRES_18\",\"expressConfig\":{\"enabled\":true},\"pscConfig\":{\"pscEnabled\":true},\"initialUser\":{\"password\":\"${EPHEMERAL_PW}\"}}" \
  "https://alloydb.googleapis.com/v1beta/projects/${PROJECT_ID}/locations/${REGION}/clusters?clusterId=${CLUSTER_ID}"
unset EPHEMERAL_PW
```

## 2. Review Plan & Apply

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # set project_id, owner_email, image_digest
terraform init
terraform plan
terraform apply
```

Open the printed `service_url` in your browser and sign in as `owner_email` via Google IAP SSO. On first boot, the container idempotently creates the 6 PostgreSQL 18 tables (`HERMES_ALLOYDB_APPLY_SCHEMA=true`) and starts Hermes immediately.

## 3. Clean Teardown

```bash
terraform destroy
gcloud alloydb clusters delete "${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}"
```
