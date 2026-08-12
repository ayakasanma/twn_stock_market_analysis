data "google_project" "current" {
  project_id = var.project_id
}

locals {
  bucket_name               = var.authority_bucket_name != "" ? var.authority_bucket_name : "${var.project_id}-twn-stock-authority"
  job_prefix                = "twn-stock"
  runtime                   = var.runtime_enabled ? { enabled = true } : {}
  active_cloudflare_project = var.publish_target == "production" ? var.cloudflare_production_project : var.cloudflare_pages_project

  apis = toset([
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])

  jobs = {
    market-close = {
      cpu     = "1"
      memory  = "4Gi"
      timeout = "3600s"
    }
    mainforce = {
      cpu     = "1"
      memory  = "4Gi"
      timeout = "7200s"
    }
    full = {
      cpu     = "2"
      memory  = "8Gi"
      timeout = "7500s"
    }
    etf = {
      cpu     = "1"
      memory  = "4Gi"
      timeout = "5400s"
    }
    kline-backfill = {
      cpu     = "1"
      memory  = "4Gi"
      timeout = "5400s"
    }
    mainforce-backfill = {
      cpu     = "1"
      memory  = "4Gi"
      timeout = "5400s"
    }
  }

  required_job_secrets = {
    CLOUDFLARE_API_TOKEN  = google_secret_manager_secret.cloudflare_api_token.secret_id
    CLOUDFLARE_ACCOUNT_ID = google_secret_manager_secret.cloudflare_account_id.secret_id
  }
  production_cloudflare_secrets = {
    CLOUDFLARE_API_TOKEN  = google_secret_manager_secret.cloudflare_production_api_token.secret_id
    CLOUDFLARE_ACCOUNT_ID = google_secret_manager_secret.cloudflare_production_account_id.secret_id
  }
  active_cloudflare_secrets = var.publish_target == "production" ? local.production_cloudflare_secrets : local.required_job_secrets
  optional_job_secrets = var.finmind_secret_enabled ? {
    FINMIND_TOKEN = google_secret_manager_secret.finmind_token.secret_id
  } : {}
  optional_r2_secrets = var.r2_backup_enabled ? {
    TWN_STOCK_R2_ACCESS_KEY_ID     = google_secret_manager_secret.r2_access_key.secret_id
    TWN_STOCK_R2_SECRET_ACCESS_KEY = google_secret_manager_secret.r2_secret_key.secret_id
  } : {}
  job_secrets = merge(local.active_cloudflare_secrets, local.optional_job_secrets, local.optional_r2_secrets)
}

resource "google_project_service" "apis" {
  for_each = local.apis
  project  = var.project_id
  service  = each.value

  disable_on_destroy = false
}

# Preserve the Google-created accounts themselves for service compatibility,
# but make the absence of their automatic basic-role grants durable in IaC.
# All workloads below use dedicated least-privilege service accounts.
resource "google_project_default_service_accounts" "deprivilege" {
  project = var.project_id
  action  = "DEPRIVILEGE"

  depends_on = [google_project_service.apis["cloudresourcemanager.googleapis.com"]]
}

resource "google_storage_bucket" "authority" {
  name                        = local.bucket_name
  location                    = upper(var.region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = false
  }

  soft_delete_policy {
    retention_duration_seconds = 0
  }

  depends_on = [google_project_service.apis["storage.googleapis.com"]]
}

resource "google_artifact_registry_repository" "pipeline" {
  location      = var.region
  repository_id = var.artifact_repository
  format        = "DOCKER"
  description   = "TWN stock Cloud Run pipeline image"

  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 2
    }
  }

  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      tag_state = "ANY"
    }
  }

  depends_on = [google_project_service.apis["artifactregistry.googleapis.com"]]
}

resource "google_service_account" "builder" {
  account_id   = "twn-stock-builder"
  display_name = "TWN stock container builder"
}

resource "google_artifact_registry_repository_iam_member" "cloud_build_writer" {
  location   = google_artifact_registry_repository.pipeline.location
  repository = google_artifact_registry_repository.pipeline.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.builder.email}"

  depends_on = [google_project_service.apis["cloudbuild.googleapis.com"]]
}

resource "google_project_iam_member" "builder_logging" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.builder.email}"
}

resource "google_project_iam_member" "builder_source_reader" {
  project = var.project_id
  role    = "roles/storage.objectViewer"
  member  = "serviceAccount:${google_service_account.builder.email}"
}

resource "google_service_account" "pipeline" {
  account_id   = "twn-stock-pipeline"
  display_name = "TWN stock transactional pipeline"
}

resource "google_service_account" "dispatcher" {
  account_id   = "twn-stock-dispatcher"
  display_name = "TWN stock scheduler dispatcher"
}

resource "google_service_account" "scheduler" {
  account_id   = "twn-stock-scheduler"
  display_name = "TWN stock Cloud Scheduler invoker"
}

# Job-level run.invoker allows the dispatcher to start a job, but the returned
# long-running operation is a regional project resource. Grant only the one
# read permission needed to reconcile that operation to terminal success.
resource "google_project_iam_custom_role" "dispatcher_operation_viewer" {
  role_id     = "twnStockDispatcherOperationViewer"
  title       = "TWN stock dispatcher operation viewer"
  description = "Read Cloud Run long-running operation status for the scheduler dispatcher."
  permissions = ["run.operations.get"]
}

resource "google_project_iam_member" "dispatcher_operation_viewer" {
  project = var.project_id
  role    = google_project_iam_custom_role.dispatcher_operation_viewer.name
  member  = "serviceAccount:${google_service_account.dispatcher.email}"
}

resource "google_project_iam_custom_role" "cutover_scheduler_viewer" {
  count       = var.cutover_enabled ? 1 : 0
  role_id     = "twnStockCutoverSchedulerViewer"
  title       = "TWN stock cutover scheduler viewer"
  description = "Prove that the five-minute dispatcher is paused before production cutover."
  permissions = ["cloudscheduler.jobs.get"]
}

resource "google_project_iam_member" "cutover_scheduler_viewer" {
  count   = var.cutover_enabled ? 1 : 0
  project = var.project_id
  role    = google_project_iam_custom_role.cutover_scheduler_viewer[0].name
  member  = "serviceAccount:${google_service_account.pipeline.email}"
}

resource "google_storage_bucket_iam_member" "pipeline_objects" {
  bucket = google_storage_bucket.authority.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.pipeline.email}"
}

resource "google_storage_bucket_iam_member" "dispatcher_objects" {
  bucket = google_storage_bucket.authority.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.dispatcher.email}"
}

resource "google_secret_manager_secret" "cloudflare_api_token" {
  secret_id = "twn-stock-cloudflare-api-token"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret" "cloudflare_account_id" {
  secret_id = "twn-stock-cloudflare-account-id"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

# Keep the established shadow account credentials independently recoverable.
# The production versions are populated only through the audited one-shot
# GitHub secret handoff and are not exposed to the pipeline service account
# until the explicit cutover gate is enabled.
resource "google_secret_manager_secret" "cloudflare_production_api_token" {
  secret_id = "twn-stock-cloudflare-production-api-token"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret" "cloudflare_production_account_id" {
  secret_id = "twn-stock-cloudflare-production-account-id"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret" "finmind_token" {
  secret_id = "twn-stock-finmind-token"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret" "r2_access_key" {
  secret_id = "twn-stock-r2-access-key-id"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret" "r2_secret_key" {
  secret_id = "twn-stock-r2-secret-access-key"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret_iam_member" "pipeline_secret_access" {
  for_each = merge(
    var.publish_target == "shadow" ? local.required_job_secrets : {},
    local.optional_job_secrets,
    local.optional_r2_secrets,
  )
  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pipeline.email}"
}

resource "google_secret_manager_secret_iam_member" "pipeline_production_secret_access" {
  for_each = var.cutover_enabled || var.publish_target == "production" ? local.production_cloudflare_secrets : {}

  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pipeline.email}"
}

resource "google_cloud_run_v2_job" "backup" {
  provider = google-beta
  count    = var.runtime_enabled ? 1 : 0

  name                = "${local.job_prefix}-backup"
  location            = var.region
  deletion_protection = var.deletion_protection
  launch_stage        = "BETA"

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      timeout         = "7200s"

      containers {
        image   = var.pipeline_image
        command = ["python", "-m", "scripts.ops.gcp_backup"]
        args    = ["--bucket", google_storage_bucket.authority.name]

        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi"
          }
        }
        env {
          name  = "TWN_STOCK_GCS_BUCKET"
          value = google_storage_bucket.authority.name
        }
        env {
          name  = "TWN_STOCK_PIPELINE_IMAGE"
          value = var.pipeline_image
        }
        dynamic "env" {
          for_each = var.r2_backup_enabled ? { endpoint = var.r2_endpoint, bucket = var.r2_bucket } : {}
          content {
            name  = env.key == "endpoint" ? "TWN_STOCK_R2_ENDPOINT" : "TWN_STOCK_R2_BUCKET"
            value = env.value
          }
        }
        env {
          name  = "TWN_STOCK_GCP_MIN_FREE_GB"
          value = "1"
        }
        dynamic "env" {
          for_each = local.optional_r2_secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
        volume_mounts {
          name       = "workspace"
          mount_path = "/workspace"
        }
      }

      volumes {
        name = "workspace"
        empty_dir {
          medium     = "DISK"
          size_limit = "10Gi"
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.pipeline_image != "" && (!var.r2_backup_enabled || (var.r2_endpoint != "" && var.r2_bucket != ""))
      error_message = "pipeline_image is required; an endpoint and bucket are required only when r2_backup_enabled=true."
    }
    ignore_changes = [launch_stage]
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_secret_manager_secret_iam_member.pipeline_secret_access,
    google_storage_bucket_iam_member.pipeline_objects,
  ]
}

resource "google_cloud_run_v2_job" "acceptance" {
  provider = google-beta
  count    = var.runtime_enabled ? 1 : 0

  name                = "${local.job_prefix}-acceptance"
  location            = var.region
  deletion_protection = var.deletion_protection
  launch_stage        = "BETA"

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      timeout         = "3600s"

      containers {
        image   = var.pipeline_image
        command = ["python", "-m", "scripts.ops.gcp_shadow_acceptance"]
        args    = ["collect", "--bucket", google_storage_bucket.authority.name]

        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi"
          }
        }
        env {
          name  = "TWN_STOCK_GCS_BUCKET"
          value = google_storage_bucket.authority.name
        }
        env {
          name  = "TWN_STOCK_PIPELINE_IMAGE"
          value = var.pipeline_image
        }
        env {
          name  = "TWN_STOCK_GCP_MIN_FREE_GB"
          value = "1"
        }
        env {
          name  = "CLOUDFLARE_SHADOW_URL"
          value = var.cloudflare_shadow_url
        }
        volume_mounts {
          name       = "workspace"
          mount_path = "/workspace"
        }
      }

      volumes {
        name = "workspace"
        empty_dir {
          medium     = "DISK"
          size_limit = "10Gi"
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.pipeline_image != ""
      error_message = "pipeline_image must be set before runtime_enabled=true."
    }
    ignore_changes = [launch_stage]
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_storage_bucket_iam_member.pipeline_objects,
  ]
}

resource "google_cloud_run_v2_job" "cutover" {
  provider = google-beta
  count    = var.runtime_enabled && var.cutover_enabled ? 1 : 0

  name     = "${local.job_prefix}-cutover"
  location = var.region
  # This is a one-shot transition tool. It must be removable in the same
  # atomic apply that switches persistent writers to production.
  deletion_protection = false
  launch_stage        = "BETA"

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      timeout         = "3600s"

      containers {
        image   = var.pipeline_image
        command = ["python", "-m", "scripts.ops.gcp_cutover"]
        args = [
          "--bucket", google_storage_bucket.authority.name,
          "--project-id", var.project_id,
          "--region", var.region,
          "--scheduler-job", "twn-stock-dispatcher",
          "--cloudflare-project", var.cloudflare_production_project,
          "--shadow-url", var.cloudflare_shadow_url,
          "--production-url", var.cloudflare_production_url,
          "--required-sessions", "5",
        ]

        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi"
          }
        }
        env {
          name  = "TWN_STOCK_GCS_BUCKET"
          value = google_storage_bucket.authority.name
        }
        env {
          name  = "TWN_STOCK_PIPELINE_IMAGE"
          value = var.pipeline_image
        }
        env {
          name  = "TWN_STOCK_GCP_MIN_FREE_GB"
          value = "1"
        }
        dynamic "env" {
          for_each = local.production_cloudflare_secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }
        volume_mounts {
          name       = "workspace"
          mount_path = "/workspace"
        }
      }

      volumes {
        name = "workspace"
        empty_dir {
          medium     = "DISK"
          size_limit = "10Gi"
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition = (
        var.pipeline_image != "" &&
        var.publish_target == "shadow" &&
        var.cloudflare_production_project != "" &&
        var.cloudflare_production_url != ""
      )
      error_message = "Cutover requires the immutable image, persistent shadow mode, and exact production Pages project/URL."
    }
    ignore_changes = [launch_stage]
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_project_iam_member.cutover_scheduler_viewer,
    google_secret_manager_secret_iam_member.pipeline_production_secret_access,
    google_storage_bucket_iam_member.pipeline_objects,
  ]
}

resource "google_cloud_run_v2_job" "writer" {
  provider = google-beta
  for_each = var.runtime_enabled ? local.jobs : {}

  name                = "${local.job_prefix}-${each.key}"
  location            = var.region
  deletion_protection = var.deletion_protection
  launch_stage        = "BETA"

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      timeout         = each.value.timeout

      containers {
        image = var.pipeline_image
        args = [
          "--bucket", google_storage_bucket.authority.name,
          "run", each.key,
          "--publish", var.publish_target,
        ]

        resources {
          limits = {
            cpu    = each.value.cpu
            memory = each.value.memory
          }
        }

        env {
          name  = "TWN_STOCK_GCS_BUCKET"
          value = google_storage_bucket.authority.name
        }
        env {
          name  = "TWN_STOCK_PIPELINE_IMAGE"
          value = var.pipeline_image
        }
        env {
          name  = "TWN_STOCK_GCP_REGION"
          value = var.region
        }
        env {
          name  = "TWN_STOCK_GCP_MIN_FREE_GB"
          value = "1"
        }
        env {
          name  = "CLOUDFLARE_PAGES_PROJECT"
          value = local.active_cloudflare_project
        }
        env {
          name  = "CLOUDFLARE_SHADOW_URL"
          value = var.cloudflare_shadow_url
        }
        dynamic "env" {
          for_each = var.publish_target == "production" ? { production = var.cloudflare_production_url } : {}
          content {
            name  = "CLOUDFLARE_PRODUCTION_URL"
            value = env.value
          }
        }

        dynamic "env" {
          for_each = local.job_secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value
                version = "latest"
              }
            }
          }
        }

        volume_mounts {
          name       = "workspace"
          mount_path = "/workspace"
        }
      }

      volumes {
        name = "workspace"
        empty_dir {
          medium     = "DISK"
          size_limit = "10Gi"
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition = (
        var.pipeline_image != "" &&
        (var.publish_target == "shadow" || (
          var.cloudflare_production_project != "" &&
          var.cloudflare_production_url != ""
        ))
      )
      # The one-shot cutover job must be removed when writers become production.
      # Runtime execution remains fail-closed on the committed GCS cutover marker.
      error_message = "The image is required; production writers also require the exact production Pages project/URL."
    }
    ignore_changes = [launch_stage]
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_secret_manager_secret_iam_member.pipeline_secret_access,
    google_secret_manager_secret_iam_member.pipeline_production_secret_access,
    google_storage_bucket_iam_member.pipeline_objects,
  ]
}

resource "google_cloud_run_v2_job" "bootstrap" {
  provider = google-beta
  count    = var.bootstrap_enabled ? 1 : 0

  name                = "${local.job_prefix}-bootstrap"
  location            = var.region
  deletion_protection = var.deletion_protection
  launch_stage        = "BETA"

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.pipeline.email
      max_retries     = 0
      timeout         = "3600s"

      containers {
        image = var.pipeline_image
        args = [
          "--bucket", google_storage_bucket.authority.name,
          "seed-preloaded",
        ]
        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi"
          }
        }
        env {
          name  = "TWN_STOCK_PIPELINE_IMAGE"
          value = var.pipeline_image
        }
        volume_mounts {
          name       = "workspace"
          mount_path = "/workspace"
        }
      }

      volumes {
        name = "workspace"
        empty_dir {
          medium     = "DISK"
          size_limit = "10Gi"
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.pipeline_image != ""
      error_message = "pipeline_image must be set before bootstrap_enabled=true."
    }
    ignore_changes = [launch_stage]
  }

  depends_on = [
    google_project_service.apis["run.googleapis.com"],
    google_storage_bucket_iam_member.pipeline_objects,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "dispatcher_invoker" {
  provider = google-beta
  for_each = google_cloud_run_v2_job.writer
  project  = var.project_id
  location = each.value.location
  name     = each.value.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.dispatcher.email}"
}

resource "google_cloud_run_v2_job_iam_member" "dispatcher_backup_invoker" {
  provider = google-beta
  count    = var.runtime_enabled ? 1 : 0
  project  = var.project_id
  location = google_cloud_run_v2_job.backup[0].location
  name     = google_cloud_run_v2_job.backup[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.dispatcher.email}"
}

resource "google_cloud_run_v2_job_iam_member" "dispatcher_acceptance_invoker" {
  provider = google-beta
  count    = var.runtime_enabled ? 1 : 0
  project  = var.project_id
  location = google_cloud_run_v2_job.acceptance[0].location
  name     = google_cloud_run_v2_job.acceptance[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.dispatcher.email}"
}

resource "google_cloud_run_v2_service" "dispatcher" {
  count = var.runtime_enabled ? 1 : 0

  name                = "twn-stock-dispatcher"
  location            = var.region
  deletion_protection = var.deletion_protection
  ingress             = "INGRESS_TRAFFIC_ALL"

  template {
    service_account = google_service_account.dispatcher.email
    timeout         = "60s"

    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }

    containers {
      image   = var.pipeline_image
      command = ["uvicorn"]
      args = [
        "scripts.ops.gcp_dispatcher:app",
        "--host", "0.0.0.0",
        "--port", "8080",
        "--loop", "asyncio",
      ]

      ports {
        container_port = 8080
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle = true
      }

      env {
        name  = "TWN_STOCK_GCS_BUCKET"
        value = google_storage_bucket.authority.name
      }
      env {
        name  = "TWN_STOCK_PIPELINE_IMAGE"
        value = var.pipeline_image
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      env {
        name  = "TWN_STOCK_GCP_REGION"
        value = var.region
      }
      env {
        name  = "TWN_STOCK_GCP_JOB_PREFIX"
        value = local.job_prefix
      }
    }
  }

  lifecycle {
    precondition {
      condition     = var.pipeline_image != ""
      error_message = "pipeline_image must be set before runtime_enabled=true."
    }
  }

  depends_on = [
    google_cloud_run_v2_job_iam_member.dispatcher_invoker,
    google_cloud_run_v2_job_iam_member.dispatcher_backup_invoker,
    google_cloud_run_v2_job_iam_member.dispatcher_acceptance_invoker,
    google_project_iam_member.dispatcher_operation_viewer,
    google_storage_bucket_iam_member.dispatcher_objects,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "scheduler_invoker" {
  count    = var.runtime_enabled ? 1 : 0
  project  = var.project_id
  location = google_cloud_run_v2_service.dispatcher[0].location
  name     = google_cloud_run_v2_service.dispatcher[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

resource "google_cloud_scheduler_job" "dispatcher" {
  count = var.runtime_enabled && var.scheduler_enabled ? 1 : 0

  name             = "twn-stock-dispatcher"
  description      = "Five-minute Taipei scheduler; the authenticated service resolves exact due stages."
  schedule         = "*/5 * * * *"
  time_zone        = "Asia/Taipei"
  region           = var.region
  attempt_deadline = "60s"

  retry_config {
    retry_count          = 2
    min_backoff_duration = "10s"
    max_backoff_duration = "60s"
    max_retry_duration   = "180s"
  }

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.dispatcher[0].uri}/dispatch"

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = google_cloud_run_v2_service.dispatcher[0].uri
    }
  }

  lifecycle {
    # Pause/resume is an explicit cutover operation. Terraform applies that
    # prepare or switch writer revisions must never resume the dispatcher.
    ignore_changes = [paused]
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.scheduler_invoker,
    google_project_service.apis["cloudscheduler.googleapis.com"],
  ]
}

resource "google_billing_budget" "pipeline" {
  count           = var.billing_account_id != "" ? 1 : 0
  billing_account = var.billing_account_id
  display_name    = "TWN stock low-cost guard"

  amount {
    specified_amount {
      currency_code = var.billing_currency_code
      units         = tostring(var.monthly_budget_amount)
    }
  }

  budget_filter {
    projects = ["projects/${data.google_project.current.number}"]
  }

  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
  }

}
