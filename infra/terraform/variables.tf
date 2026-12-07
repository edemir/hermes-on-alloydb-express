variable "project_id" {
  description = "Target Google Cloud project ID (must belong to a Google Cloud Organization for native Cloud Run IAP)."
  type        = string
}

variable "region" {
  description = "GCP region supporting AlloyDB Express (e.g. us-west1, europe-west2, asia-southeast1)."
  type        = string
  default     = "us-west1"

  validation {
    condition = contains([
      "us-west1",
      "europe-west2",
      "asia-southeast1",
      "asia-east1",
      "asia-east2",
      "asia-northeast1",
      "australia-southeast1",
    ], var.region)
    error_message = "AlloyDB Express requires a supported region: us-west1, europe-west2, asia-southeast1, asia-east1, asia-east2, asia-northeast1, or australia-southeast1."
  }
}

variable "owner_email" {
  description = "Google email address of the single owner authorized via Google Cloud IAP SSO (e.g. alice@company.com)."
  type        = string

  validation {
    condition     = can(regex("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", var.owner_email))
    error_message = "owner_email must be a bare email address (without a 'user:' prefix)."
  }
}

variable "image_digest" {
  description = "Digest-pinned container image built from source in your own Artifact Registry (must contain @sha256:)."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "image_digest must be pinned to an immutable @sha256:<64-hex> digest."
  }
}

variable "service_name" {
  description = "Cloud Run service name (also prefixes the migrate and smoke Cloud Run Jobs)."
  type        = string
  default     = "hermes-alloydb"
}

variable "cluster_id" {
  description = "Dedicated AlloyDB Express cluster ID for this owner/project."
  type        = string
  default     = "hermes-express"
}

variable "vpc_network" {
  description = "Existing VPC network name used for Direct VPC Egress and the AlloyDB PSC endpoint."
  type        = string
  default     = "default"
}

variable "vpc_subnet" {
  description = "Existing VPC subnetwork name in var.region (Private Google Access must be enabled)."
  type        = string
  default     = "default"
}

variable "create_private_dns_zone" {
  description = "Create the private Cloud DNS zone for <region>.alloydb-psc.goog. Set false if one already exists in this VPC."
  type        = bool
  default     = true
}

variable "existing_private_dns_zone_name" {
  description = "Existing private Cloud DNS managed zone name when create_private_dns_zone = false."
  type        = string
  default     = ""
}

variable "gcs_media_bucket" {
  description = "Optional existing GCS bucket name for >64 KB media offload via GCS API. Leave empty for zero-GCS mode."
  type        = string
  default     = ""
}

variable "admin_sa_id" {
  description = "Service Account ID for the VPC schema migration Cloud Run Job (AlloyDB superuser)."
  type        = string
  default     = "sa-hermes-admin"
}

variable "runtime_sa_id" {
  description = "Service Account ID for the Hermes Cloud Run Service (least-privilege DML + Vertex AI)."
  type        = string
  default     = "sa-hermes-runtime"
}

variable "deletion_protection" {
  description = "Protect AlloyDB Express cluster and Cloud Run service from accidental terraform destroy."
  type        = bool
  default     = false
}
