# Auditable Terraform Blueprint — Hermes Agent on AlloyDB Express

Pure declarative HCL with **zero `local-exec` shell hooks** and **zero third-party container registries**. You build the container from source inside your own GCP project, audit every resource and IAM binding via `terraform plan`, apply, and tear down cleanly with `terraform destroy`.

## Prerequisites

- A GCP project inside a Google Cloud Organization (required for native Cloud Run IAP).
- Existing VPC + subnet with Private Google Access enabled (`default` / `default` works out of the box).
- `gcloud` and `terraform >= 1.6` (or Google Cloud Shell, which includes both).

## 1. Build From Source & Create the Empty AlloyDB Express Cluster

Audit [deploy/docker/Dockerfile](../../deploy/docker/Dockerfile) and build the image directly into your own Artifact Registry, and create the empty AlloyDB Express (`POSTGRES_18`, PSC) cluster via the `v1beta` REST API *(required until `hashicorp/google-beta >= 8.13.0` publishes `express_config` from PR #20239 so Terraform never accidentally provisions a Standard cluster)*:

```bash
export PROJECT_ID="my-gcp-project"
export REGION="us-west1"
export CLUSTER_ID="hermes-express"
export IMAGE_TAG="${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb:latest"

# 1a. Enable build & AlloyDB APIs and build container from source in your own project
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

# Resolve immutable @sha256 digest
DIGEST="$(gcloud artifacts docker images describe "${IMAGE_TAG}" --project="${PROJECT_ID}" --format='value(image_summary.digest)')"
echo "image_digest = \"${REGION}-docker.pkg.dev/${PROJECT_ID}/hermes-images/hermes-alloydb@${DIGEST}\""

# 1b. Create the empty AlloyDB Express (POSTGRES_18, PSC) cluster (random unused bootstrap password;
#     all runtime and migration access uses passwordless IAM database authentication)
EPHEMERAL_PW="Aa1!$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 24)#9z"
curl -fsSL -X POST \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -H "X-Goog-User-Project: ${PROJECT_ID}" \
  -d "{\"databaseVersion\":\"POSTGRES_18\",\"expressConfig\":{\"enabled\":true},\"pscConfig\":{\"pscEnabled\":true},\"initialUser\":{\"password\":\"${EPHEMERAL_PW}\"}}" \
  "https://alloydb.googleapis.com/v1beta/projects/${PROJECT_ID}/locations/${REGION}/clusters?clusterId=${CLUSTER_ID}"
unset EPHEMERAL_PW
```

## 2. Inspect the Plan & Apply

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your project_id, owner_email, and image_digest

terraform init
terraform plan   # Review every API, SA, IAM role, AlloyDB PSC primary, DNS record, Cloud Run Job/Service, and IAP rule
terraform apply
```

## 3. Run One-Time Schema Migration (and Optional Smoke Test)

Run the exact commands printed by `terraform output`:

```bash
# Creates the 6 PG 18 tables, sets CONNECTION LIMIT 120 on the runtime role, and grants DML
$(terraform output -raw migrate_command)

# Optional: verify live hybrid search, v2 checkpoints, read-only SQL guard, and >64 KB media gate
$(terraform output -raw smoke_command)
```

Open the printed `service_url` in your browser and sign in with `owner_email` via Google IAP Single Sign-On.

## 4. Clean Teardown

```bash
terraform destroy

# Delete the empty AlloyDB Express cluster after Terraform tears down the primary instance & endpoints
gcloud alloydb clusters delete "${CLUSTER_ID}" --region="${REGION}" --project="${PROJECT_ID}"
```
