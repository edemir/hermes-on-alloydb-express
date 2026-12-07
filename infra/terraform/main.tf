# ============================================================================
# Hermes Agent on AlloyDB Express (PostgreSQL 18) — Auditable GCP Blueprint
#
# Architecture:
#   - 1 owner -> 1 Hermes profile -> 1 dedicated AlloyDB Express cluster
#   - True Google Cloud IAP Single Sign-On (zero Secret Manager passwords)
#   - Zero GCS FUSE (state + <=64 KB files in PG 18; disposable UI state.db
#     cache rebuilt cleanly from AlloyDB Express on cold start)
#   - Scale-to-zero ($0 idle compute: Cloud Run minScale=0 + AlloyDB Express
#     15-minute auto-pause with pool_min=0 and zero-SQL health probes)
#   - Pure declarative HCL (no hidden local-exec scripts)
# ============================================================================

locals {
  required_apis = toset([
    "compute.googleapis.com",
    "dns.googleapis.com",
    "networkconnectivity.googleapis.com",
    "servicenetworking.googleapis.com",
    "alloydb.googleapis.com",
    "run.googleapis.com",
    "iap.googleapis.com",
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
  ])

  db_admin_role          = "${var.admin_sa_id}@${var.project_id}.iam"
  db_admin_role_urlenc   = replace(local.db_admin_role, "@", "%40")
  db_runtime_role        = "${var.runtime_sa_id}@${var.project_id}.iam"
  db_runtime_role_urlenc = replace(local.db_runtime_role, "@", "%40")

  alloydb_instance_uri = "projects/${var.project_id}/locations/${var.region}/clusters/${var.cluster_id}/instances/primary"
  iap_service_agent    = "service-${data.google_project.current.number}@gcp-sa-iap.iam.gserviceaccount.com"

  dns_zone_name = var.create_private_dns_zone ? google_dns_managed_zone.alloydb_psc[0].name : var.existing_private_dns_zone_name
  psc_dns_raw   = google_alloydb_instance.primary.psc_instance_config[0].psc_dns_name
  psc_dns_fqdn  = endswith(local.psc_dns_raw, ".") ? local.psc_dns_raw : "${local.psc_dns_raw}."
}

data "google_project" "current" {
  project_id = var.project_id
}

data "google_compute_network" "vpc" {
  name    = var.vpc_network
  project = var.project_id

  depends_on = [google_project_service.apis["compute.googleapis.com"]]
}

data "google_compute_subnetwork" "subnet" {
  name    = var.vpc_subnet
  region  = var.region
  project = var.project_id

  depends_on = [google_project_service.apis["compute.googleapis.com"]]
}

# ----------------------------------------------------------------------------
# 1. APIs & Google Cloud IAP Service Identity
# ----------------------------------------------------------------------------
resource "google_project_service" "apis" {
  for_each = local.required_apis

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_project_service_identity" "iap" {
  provider = google-beta

  project = var.project_id
  service = "iap.googleapis.com"

  depends_on = [google_project_service.apis["iap.googleapis.com"]]
}

# ----------------------------------------------------------------------------
# 2. Dedicated Admin (DDL) and Runtime (DML + Vertex AI) Service Accounts
# ----------------------------------------------------------------------------
resource "google_service_account" "admin" {
  account_id   = var.admin_sa_id
  display_name = "Hermes AlloyDB Express Admin (${var.service_name})"
  project      = var.project_id
}

resource "google_service_account" "runtime" {
  account_id   = var.runtime_sa_id
  display_name = "Hermes AlloyDB Express Runtime (${var.service_name})"
  project      = var.project_id
}

resource "google_project_iam_member" "admin_roles" {
  for_each = toset([
    "roles/alloydb.client",
    "roles/alloydb.databaseUser",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.admin.email}"
}

resource "google_project_iam_member" "runtime_roles" {
  for_each = toset([
    "roles/alloydb.client",
    "roles/alloydb.databaseUser",
    "roles/aiplatform.user",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_storage_bucket_iam_member" "optional_media_bucket" {
  count = var.gcs_media_bucket != "" ? 1 : 0

  bucket = var.gcs_media_bucket
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# ----------------------------------------------------------------------------
# 3. Dedicated AlloyDB Express (PostgreSQL 18, PSC, IAM-Only)
#
# Note: AlloyDB Express (`express_config { enabled = true }`) was merged into
# `hashicorp/terraform-provider-google-beta` (PR #20239) after v8.12.0.
# Until v8.13.0 is published, Step 1 in infra/terraform/README.md creates the
# empty Express cluster via the v1beta REST API (so Terraform never accidentally
# provisions a Standard cluster), and Terraform manages the primary instance,
# PSC endpoint, Cloud DNS, IAM users, Cloud Run jobs/service, and IAP bindings.
# ----------------------------------------------------------------------------
data "google_alloydb_cluster" "express" {
  cluster_id = var.cluster_id
  location   = var.region
  project    = var.project_id

  depends_on = [
    google_project_service.apis["alloydb.googleapis.com"],
    google_project_service.apis["servicenetworking.googleapis.com"],
  ]
}

resource "google_alloydb_instance" "primary" {
  provider = google-beta

  cluster           = data.google_alloydb_cluster.express.name
  instance_id       = "primary"
  instance_type     = "PRIMARY"
  availability_type = "ZONAL"

  machine_config {
    cpu_count = 1
  }

  psc_instance_config {
    allowed_consumer_projects = [data.google_project.current.number]
  }

  database_flags = {
    "alloydb.iam_authentication"                   = "on"
    "google_ml_integration.enable_model_support"   = "on"
    "google_ml_integration.enable_ai_query_engine" = "on"
  }
}

# ----------------------------------------------------------------------------
# 4. Deterministic Private Service Connect (PSC) Endpoint + Private Cloud DNS
# ----------------------------------------------------------------------------
resource "google_compute_address" "psc_ip" {
  name         = "${var.cluster_id}-psc-ip"
  region       = var.region
  project      = var.project_id
  address_type = "INTERNAL"
  purpose      = "GCE_ENDPOINT"
  subnetwork   = data.google_compute_subnetwork.subnet.id
}

resource "google_compute_forwarding_rule" "psc_endpoint" {
  name                  = "${var.cluster_id}-psc-ep"
  region                = var.region
  project               = var.project_id
  network               = data.google_compute_network.vpc.id
  ip_address            = google_compute_address.psc_ip.id
  target                = google_alloydb_instance.primary.psc_instance_config[0].service_attachment_link
  load_balancing_scheme = ""
}

resource "google_dns_managed_zone" "alloydb_psc" {
  count = var.create_private_dns_zone ? 1 : 0

  name        = "hermes-alloydb-psc-${var.region}"
  project     = var.project_id
  dns_name    = "${var.region}.alloydb-psc.goog."
  description = "Private DNS zone for AlloyDB Express PSC endpoints in ${var.region}"
  visibility  = "private"

  private_visibility_config {
    networks {
      network_url = data.google_compute_network.vpc.id
    }
  }

  depends_on = [google_project_service.apis["dns.googleapis.com"]]
}

resource "google_dns_record_set" "alloydb_psc_a" {
  name         = local.psc_dns_fqdn
  project      = var.project_id
  managed_zone = local.dns_zone_name
  type         = "A"
  ttl          = 60
  rrdatas      = [google_compute_address.psc_ip.address]
}

# ----------------------------------------------------------------------------
# 5. AlloyDB IAM Database Users (Admin Superuser + Least-Privilege Runtime)
# ----------------------------------------------------------------------------
resource "google_alloydb_user" "admin" {
  cluster        = data.google_alloydb_cluster.express.name
  user_id        = local.db_admin_role
  user_type      = "ALLOYDB_IAM_USER"
  database_roles = ["alloydbsuperuser"]

  depends_on = [google_alloydb_instance.primary]
}

resource "google_alloydb_user" "runtime" {
  cluster   = data.google_alloydb_cluster.express.name
  user_id   = local.db_runtime_role
  user_type = "ALLOYDB_IAM_USER"

  depends_on = [google_alloydb_instance.primary]
}

# ----------------------------------------------------------------------------
# 6. VPC Cloud Run Jobs (Admin Schema Migrate + Optional Live PG 18 Smoke Test)
# ----------------------------------------------------------------------------
resource "google_cloud_run_v2_job" "migrate" {
  name                = "${var.service_name}-migrate"
  location            = var.region
  project             = var.project_id
  launch_stage        = "BETA"
  deletion_protection = false

  template {
    task_count = 1
    template {
      max_retries     = 1
      timeout         = "300s"
      service_account = google_service_account.admin.email

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = var.vpc_network
          subnetwork = var.vpc_subnet
        }
      }

      containers {
        name       = "migrate"
        image      = var.image_digest
        args       = ["migrate"]
        depends_on = ["alloydb-proxy"]

        env {
          name  = "HERMES_HOME"
          value = "/tmp/hermes"
        }
        env {
          name  = "HERMES_ALLOYDB_DSN"
          value = "postgresql://${local.db_admin_role_urlenc}@127.0.0.1:5432/postgres?connect_timeout=35"
        }
        env {
          name  = "DB_RUNTIME_ROLE"
          value = local.db_runtime_role
        }
        env {
          name  = "HERMES_ALLOYDB_RESET_SCHEMA"
          value = "false"
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
      }

      containers {
        name  = "alloydb-proxy"
        image = "gcr.io/alloydb-connectors/alloydb-auth-proxy:latest"
        args = [
          local.alloydb_instance_uri,
          "--psc",
          "--auto-iam-authn",
          "--address=127.0.0.1",
          "--port=5432",
          "--health-check",
          "--http-address=0.0.0.0",
          "--http-port=9090",
        ]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        startup_probe {
          http_get {
            path = "/startup"
            port = 9090
          }
          period_seconds    = 2
          failure_threshold = 20
        }
      }
    }
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_alloydb_user.admin,
    google_alloydb_user.runtime,
    google_compute_forwarding_rule.psc_endpoint,
    google_dns_record_set.alloydb_psc_a,
    google_project_iam_member.admin_roles,
  ]
}

resource "google_cloud_run_v2_job" "smoke" {
  name                = "${var.service_name}-smoke"
  location            = var.region
  project             = var.project_id
  launch_stage        = "BETA"
  deletion_protection = false

  template {
    task_count = 1
    template {
      max_retries     = 0
      timeout         = "300s"
      service_account = google_service_account.runtime.email

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = var.vpc_network
          subnetwork = var.vpc_subnet
        }
      }

      containers {
        name       = "smoke"
        image      = var.image_digest
        args       = ["smoke"]
        depends_on = ["alloydb-proxy"]

        env {
          name  = "HERMES_HOME"
          value = "/tmp/hermes"
        }
        env {
          name  = "HERMES_ALLOYDB_DSN"
          value = "postgresql://${local.db_runtime_role_urlenc}@127.0.0.1:5432/postgres?connect_timeout=35"
        }
        env {
          name  = "VIBE_DB_POOL_MIN"
          value = "0"
        }
        env {
          name  = "VIBE_DB_POOL_MAX"
          value = "4"
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
      }

      containers {
        name  = "alloydb-proxy"
        image = "gcr.io/alloydb-connectors/alloydb-auth-proxy:latest"
        args = [
          local.alloydb_instance_uri,
          "--psc",
          "--auto-iam-authn",
          "--address=127.0.0.1",
          "--port=5432",
          "--health-check",
          "--http-address=0.0.0.0",
          "--http-port=9090",
        ]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        startup_probe {
          http_get {
            path = "/startup"
            port = 9090
          }
          period_seconds    = 2
          failure_threshold = 20
        }
      }
    }
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_alloydb_user.runtime,
    google_compute_forwarding_rule.psc_endpoint,
    google_dns_record_set.alloydb_psc_a,
    google_project_iam_member.runtime_roles,
  ]
}

# ----------------------------------------------------------------------------
# 7. Cloud Run Gen2 Service (Hermes Webapp + IAP SSO Proxy + AlloyDB Sidecar)
# ----------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "hermes" {
  provider = google-beta

  name                = var.service_name
  location            = var.region
  project             = var.project_id
  ingress             = "INGRESS_TRAFFIC_ALL"
  iap_enabled         = true
  launch_stage        = "BETA"
  deletion_protection = var.deletion_protection

  template {
    service_account                  = google_service_account.runtime.email
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 40
    timeout                          = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = 10 # 10 * pool_max(10) = 100 conns <= 120 role cap < 200 Express cap
    }

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = var.vpc_network
        subnetwork = var.vpc_subnet
      }
    }

    containers {
      name       = "hermes"
      image      = var.image_digest
      args       = ["gateway"]
      depends_on = ["alloydb-proxy"]

      ports {
        container_port = 8080
      }

      resources {
        cpu_idle          = false
        startup_cpu_boost = true
        limits = {
          cpu    = "2"
          memory = "2Gi"
        }
      }

      env {
        name  = "HERMES_HOME"
        value = "/tmp/hermes"
      }
      env {
        name  = "HERMES_ALLOYDB_DSN"
        value = "postgresql://${local.db_runtime_role_urlenc}@127.0.0.1:5432/postgres?connect_timeout=35"
      }
      env {
        name  = "VIBE_DB_POOL_MIN"
        value = "0"
      }
      env {
        name  = "VIBE_DB_POOL_MAX"
        value = "10"
      }
      env {
        name  = "HERMES_ALLOYDB_CONNECT_TIMEOUT"
        value = "35"
      }
      env {
        name  = "HERMES_ALLOYDB_GCS_BUCKET"
        value = var.gcs_media_bucket
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = "global"
      }
      env {
        name  = "HERMES_IAP_OWNER_EMAIL"
        value = var.owner_email
      }
      env {
        name  = "HERMES_INTERNAL_HOST"
        value = "127.0.0.1"
      }
      env {
        name  = "HERMES_INTERNAL_PORT"
        value = "9120"
      }

      startup_probe {
        http_get {
          path = "/_iap_proxy/alive"
          port = 8080
        }
        initial_delay_seconds = 3
        period_seconds        = 5
        failure_threshold     = 24
      }

      liveness_probe {
        http_get {
          path = "/_iap_proxy/alive"
          port = 8080
        }
        period_seconds    = 30
        failure_threshold = 3
      }
    }

    containers {
      name  = "alloydb-proxy"
      image = "gcr.io/alloydb-connectors/alloydb-auth-proxy:latest"
      args = [
        local.alloydb_instance_uri,
        "--psc",
        "--auto-iam-authn",
        "--address=127.0.0.1",
        "--port=5432",
        "--health-check",
        "--http-address=0.0.0.0",
        "--http-port=9090",
      ]

      resources {
        cpu_idle = false
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      startup_probe {
        http_get {
          path = "/startup"
          port = 9090
        }
        period_seconds    = 2
        failure_threshold = 20
      }
    }
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_project_service_identity.iap,
    google_alloydb_user.runtime,
    google_compute_forwarding_rule.psc_endpoint,
    google_dns_record_set.alloydb_psc_a,
    google_project_iam_member.runtime_roles,
  ]
}

# ----------------------------------------------------------------------------
# 8. Native Cloud Run IAP & Invoker IAM Bindings (Single Owner)
# ----------------------------------------------------------------------------
resource "google_cloud_run_v2_service_iam_member" "iap_agent_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.hermes.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.iap_service_agent}"

  depends_on = [google_project_service_identity.iap]
}

resource "google_cloud_run_v2_service_iam_member" "owner_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.hermes.name
  role     = "roles/run.invoker"
  member   = "user:${var.owner_email}"
}

resource "google_iap_web_cloud_run_service_iam_member" "owner_iap_accessor" {
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.hermes.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "user:${var.owner_email}"
}
