# ============================================================================
# Minimal Terraform Blueprint — Hermes Agent on AlloyDB Express (PG 18)
#
# 13 resource blocks, zero local-exec, zero Secret Manager passwords, zero GCS:
#   - Dedicated AlloyDB Express cluster -> Zonal 1-CPU PSC primary + IAM user
#   - Deterministic PSC forwarding rule + private Cloud DNS A record
#   - 1 Service Account (AlloyDB IAM + Vertex AI Gemini 4 Neon)
#   - Cloud Run Gen2 Service behind native IAP SSO (min=0, auto-schema on boot)
# ============================================================================

locals {
  apis = toset([
    "compute.googleapis.com",
    "dns.googleapis.com",
    "servicenetworking.googleapis.com",
    "alloydb.googleapis.com",
    "run.googleapis.com",
    "iap.googleapis.com",
    "aiplatform.googleapis.com",
  ])

  sa_id          = "sa-${substr(var.service_name, 0, 27)}"
  db_role        = "${local.sa_id}@${var.project_id}.iam"
  db_role_urlenc = replace(local.db_role, "@", "%40")
  instance_uri   = "projects/${var.project_id}/locations/${var.region}/clusters/${var.cluster_id}/instances/primary"
  iap_sa         = "service-${data.google_project.current.number}@gcp-sa-iap.iam.gserviceaccount.com"
  alloydb_sa     = "service-${data.google_project.current.number}@gcp-sa-alloydb.iam.gserviceaccount.com"
  dns_zone_name  = var.create_private_dns_zone ? google_dns_managed_zone.psc[0].name : var.existing_private_dns_zone_name
  psc_dns_raw    = google_alloydb_instance.primary.psc_instance_config[0].psc_dns_name
  psc_dns_fqdn   = endswith(local.psc_dns_raw, ".") ? local.psc_dns_raw : "${local.psc_dns_raw}."
}

data "google_project" "current" {
  project_id = var.project_id
}

data "google_compute_network" "vpc" {
  name       = var.vpc_network
  project    = var.project_id
  depends_on = [google_project_service.apis["compute.googleapis.com"]]
}

data "google_compute_subnetwork" "subnet" {
  name       = var.vpc_subnet
  region     = var.region
  project    = var.project_id
  depends_on = [google_project_service.apis["compute.googleapis.com"]]
}

# 1. APIs + Cloud IAP Service Identity
resource "google_project_service" "apis" {
  for_each           = local.apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_project_service_identity" "iap" {
  provider   = google-beta
  project    = var.project_id
  service    = "iap.googleapis.com"
  depends_on = [google_project_service.apis["iap.googleapis.com"]]
}

# 2. Single Dedicated Runtime Service Account (AlloyDB IAM + Vertex AI)
resource "google_service_account" "hermes" {
  account_id   = local.sa_id
  display_name = "Hermes on AlloyDB Express (${var.service_name})"
  project      = var.project_id
}

resource "google_project_iam_member" "hermes_roles" {
  for_each = toset(["roles/alloydb.client", "roles/alloydb.databaseUser", "roles/aiplatform.user"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.hermes.email}"
}

resource "google_project_iam_member" "alloydb_vertex" {
  project    = var.project_id
  role       = "roles/aiplatform.user"
  member     = "serviceAccount:${local.alloydb_sa}"
  depends_on = [google_project_service.apis["alloydb.googleapis.com"]]
}

# 3. AlloyDB Express Zonal 1-CPU PSC Primary + IAM Database User
# Note: References the Express cluster created in Step 1b of README.md until
# hashicorp/google-beta >= 8.13.0 publishes express_config (PR #20239).
data "google_alloydb_cluster" "express" {
  cluster_id = var.cluster_id
  location   = var.region
  project    = var.project_id
  depends_on = [google_project_service.apis["alloydb.googleapis.com"]]
}

resource "google_alloydb_instance" "primary" {
  provider          = google-beta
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

resource "google_alloydb_user" "hermes" {
  cluster        = data.google_alloydb_cluster.express.name
  user_id        = local.db_role
  user_type      = "ALLOYDB_IAM_USER"
  database_roles = ["alloydbsuperuser"]
  depends_on     = [google_alloydb_instance.primary]
}

# 4. Deterministic PSC Endpoint + Private Cloud DNS
resource "google_compute_address" "psc_ip" {
  name         = "${var.cluster_id}-psc-ip"
  region       = var.region
  project      = var.project_id
  address_type = "INTERNAL"
  purpose      = "GCE_ENDPOINT"
  subnetwork   = data.google_compute_subnetwork.subnet.id
}

resource "google_compute_forwarding_rule" "psc_ep" {
  name                  = "${var.cluster_id}-psc-ep"
  region                = var.region
  project               = var.project_id
  network               = data.google_compute_network.vpc.id
  ip_address            = google_compute_address.psc_ip.id
  target                = google_alloydb_instance.primary.psc_instance_config[0].service_attachment_link
  load_balancing_scheme = ""
}

resource "google_dns_managed_zone" "psc" {
  count      = var.create_private_dns_zone ? 1 : 0
  name       = "hermes-alloydb-psc-${var.region}"
  project    = var.project_id
  dns_name   = "${var.region}.alloydb-psc.goog."
  visibility = "private"
  depends_on = [google_project_service.apis["dns.googleapis.com"]]
  private_visibility_config {
    networks {
      network_url = data.google_compute_network.vpc.id
    }
  }
}

resource "google_dns_record_set" "psc_a" {
  name         = local.psc_dns_fqdn
  project      = var.project_id
  managed_zone = local.dns_zone_name
  type         = "A"
  ttl          = 60
  rrdatas      = [google_compute_address.psc_ip.address]
}

# 5. Cloud Run Gen2 Service (Hermes + IAP SSO Proxy + AlloyDB Auth Proxy)
resource "google_cloud_run_v2_service" "hermes" {
  provider            = google-beta
  name                = var.service_name
  location            = var.region
  project             = var.project_id
  ingress             = "INGRESS_TRAFFIC_ALL"
  iap_enabled         = true
  launch_stage        = "BETA"
  deletion_protection = var.deletion_protection

  template {
    service_account                  = google_service_account.hermes.email
    execution_environment            = "EXECUTION_ENVIRONMENT_GEN2"
    max_instance_request_concurrency = 40
    timeout                          = "300s"

    scaling {
      min_instance_count = 0
      max_instance_count = 10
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

      ports { container_port = 8080 }

      resources {
        cpu_idle          = false
        startup_cpu_boost = true
        limits            = { cpu = "2", memory = "2Gi" }
      }

      env {
        name  = "HERMES_HOME"
        value = "/tmp/hermes"
      }
      env {
        name  = "HERMES_ALLOYDB_DSN"
        value = "postgresql://${local.db_role_urlenc}@127.0.0.1:5432/postgres?connect_timeout=35"
      }
      env {
        name  = "HERMES_ALLOYDB_APPLY_SCHEMA"
        value = "true"
      }
      env {
        name  = "HERMES_ALLOYDB_ENABLE_EMBEDDINGS"
        value = "true"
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
        local.instance_uri,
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
        limits   = { cpu = "1", memory = "512Mi" }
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
    google_alloydb_user.hermes,
    google_compute_forwarding_rule.psc_ep,
    google_dns_record_set.psc_a,
    google_project_iam_member.hermes_roles,
  ]
}

# 6. Native IAP SSO Access (IAP Service Agent + Single Owner)
resource "google_cloud_run_v2_service_iam_member" "iap_agent" {
  project    = var.project_id
  location   = var.region
  name       = google_cloud_run_v2_service.hermes.name
  role       = "roles/run.invoker"
  member     = "serviceAccount:${local.iap_sa}"
  depends_on = [google_project_service_identity.iap]
}

resource "google_iap_web_cloud_run_service_iam_member" "owner" {
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.hermes.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "user:${var.owner_email}"
}
