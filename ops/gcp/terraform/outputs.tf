output "authority_bucket" {
  value = google_storage_bucket.authority.name
}

output "artifact_repository_url" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.pipeline.repository_id}"
}

output "builder_service_account" {
  value = google_service_account.builder.email
}

output "bootstrap_job" {
  value = var.bootstrap_enabled ? google_cloud_run_v2_job.bootstrap[0].name : null
}

output "acceptance_job" {
  value = var.runtime_enabled ? google_cloud_run_v2_job.acceptance[0].name : null
}

output "cutover_job" {
  value = var.runtime_enabled && var.cutover_enabled ? google_cloud_run_v2_job.cutover[0].name : null
}

output "backup_job" {
  value = var.runtime_enabled ? google_cloud_run_v2_job.backup[0].name : null
}

output "dispatcher_url" {
  value = var.runtime_enabled ? google_cloud_run_v2_service.dispatcher[0].uri : null
}

output "writer_jobs" {
  value = var.runtime_enabled ? { for stage, job in google_cloud_run_v2_job.writer : stage => job.name } : {}
}

output "scheduler_enabled" {
  value = var.runtime_enabled && var.scheduler_enabled
}
