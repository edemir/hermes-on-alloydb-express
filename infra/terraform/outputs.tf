output "service_url" {
  description = "IAP-protected Hermes Webapp URL (Google Single Sign-On for var.owner_email)."
  value       = google_cloud_run_v2_service.hermes.uri
}

output "migrate_command" {
  description = "Run once after initial terraform apply to create PG 18 tables, set CONNECTION LIMIT 120, and grant runtime DML."
  value       = "gcloud run jobs execute ${google_cloud_run_v2_job.migrate.name} --region=${var.region} --project=${var.project_id} --wait"
}

output "smoke_command" {
  description = "Optional live PG 18 integration verification against AlloyDB Express."
  value       = "gcloud run jobs execute ${google_cloud_run_v2_job.smoke.name} --region=${var.region} --project=${var.project_id} --wait"
}

output "alloydb_cluster" {
  description = "Dedicated AlloyDB Express cluster resource name."
  value       = data.google_alloydb_cluster.express.name
}

output "psc_endpoint_ip" {
  description = "Internal VPC IP address of the AlloyDB Express PSC forwarding rule."
  value       = google_compute_address.psc_ip.address
}

output "psc_dns_name" {
  description = "Private Cloud DNS record resolving to the AlloyDB Express PSC endpoint."
  value       = google_dns_record_set.alloydb_psc_a.name
}

output "runtime_service_account" {
  description = "Least-privilege Cloud Run runtime Service Account email."
  value       = google_service_account.runtime.email
}
