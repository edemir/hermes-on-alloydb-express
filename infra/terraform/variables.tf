variable "project_id" {
  description = "Target Google Cloud project ID (must belong to a Google Cloud Organization for native Cloud Run IAP)."
  type        = string
}

variable "owner_email" {
  description = "Google email of the single owner authorized via Google Cloud IAP SSO (e.g. alice@company.com)."
  type        = string

  validation {
    condition     = can(regex("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$", var.owner_email))
    error_message = "owner_email must be a bare email address (without a 'user:' prefix)."
  }
}

variable "image_digest" {
  description = "Immutable @sha256 container image built from source in your own Artifact Registry."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.image_digest))
    error_message = "image_digest must be pinned to an immutable @sha256:<64-hex> digest."
  }
}

variable "region" {
  description = "GCP region supporting AlloyDB Express."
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
    error_message = "Unsupported AlloyDB Express region."
  }
}

variable "service_name" {
  description = "Cloud Run service name (also names the dedicated Service Account)."
  type        = string
  default     = "hermes-alloydb"
}

variable "cluster_id" {
  description = "Dedicated AlloyDB Express cluster ID for this owner."
  type        = string
  default     = "hermes-express"
}

variable "vpc_network" {
  description = "Existing VPC network name for Direct VPC Egress and the AlloyDB PSC endpoint."
  type        = string
  default     = "default"
}

variable "vpc_subnet" {
  description = "Existing VPC subnetwork name in var.region (with Private Google Access enabled)."
  type        = string
  default     = "default"
}

variable "create_private_dns_zone" {
  description = "Create the private Cloud DNS zone for <region>.alloydb-psc.goog. Set false if one already exists."
  type        = bool
  default     = true
}

variable "existing_private_dns_zone_name" {
  description = "Existing private Cloud DNS zone name when create_private_dns_zone = false."
  type        = string
  default     = ""
}

variable "deletion_protection" {
  description = "Prevent accidental terraform destroy of the Cloud Run service."
  type        = bool
  default     = false
}
