variable "project_id" {
  description = "Google Cloud project ID with billing enabled."
  type        = string
}

variable "region" {
  description = "Cloud Run, Cloud Storage, Artifact Registry, and Scheduler region."
  type        = string
  default     = "us-west1"

  validation {
    condition     = contains(["us-west1", "us-east1"], var.region)
    error_message = "Use a US Always Free storage region that also supports Cloud Run ephemeral disk."
  }
}

variable "authority_bucket_name" {
  description = "Globally unique GCS bucket name; empty derives one from the project ID."
  type        = string
  default     = ""
}

variable "artifact_repository" {
  description = "Artifact Registry Docker repository name."
  type        = string
  default     = "twn-stock"
}

variable "pipeline_image" {
  description = "Immutable @sha256 digest reference built from Dockerfile.pipeline."
  type        = string
  default     = ""

  validation {
    condition = (
      var.pipeline_image == "" ||
      can(regex("@sha256:[0-9a-f]{64}$", var.pipeline_image))
    )
    error_message = "pipeline_image must be empty or an immutable @sha256 digest reference."
  }
}

variable "runtime_enabled" {
  description = "Create Cloud Run jobs/service after the image and secret versions exist."
  type        = bool
  default     = false
}

variable "bootstrap_enabled" {
  description = "Create only the authority bootstrap job before runtime secrets or writer jobs exist."
  type        = bool
  default     = false
}

variable "scheduler_enabled" {
  description = "Enable the five-minute dispatcher only after authority seed and manual shadow smoke."
  type        = bool
  default     = false
}

variable "cutover_enabled" {
  description = "Create the manual one-shot production cutover job; leave false until production account access is ready."
  type        = bool
  default     = false
}

variable "publish_target" {
  description = "Persistent writer destination; switch from shadow to production only after cutover evidence commits."
  type        = string
  default     = "shadow"

  validation {
    condition     = contains(["shadow", "production"], var.publish_target)
    error_message = "publish_target must be shadow or production."
  }
}

variable "finmind_secret_enabled" {
  description = "Expose the optional FinMind secret to writer jobs after a version has been added."
  type        = bool
  default     = false
}

variable "cloudflare_pages_project" {
  description = "Cloudflare Pages project used for GCP shadow deployments."
  type        = string
  default     = "twn-stock-market-analysis"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,57}[a-z0-9]$", var.cloudflare_pages_project))
    error_message = "cloudflare_pages_project must be a valid Pages project slug."
  }
}

variable "cloudflare_shadow_url" {
  description = "Exact HTTPS branch-preview URL verified after every shadow deployment."
  type        = string
  default     = "https://gcp-shadow.twn-stock-market-analysis.pages.dev"

  validation {
    condition     = can(regex("^https://[a-z0-9.-]+\\.pages\\.dev$", var.cloudflare_shadow_url))
    error_message = "cloudflare_shadow_url must be an HTTPS pages.dev URL."
  }
}

variable "cloudflare_production_project" {
  description = "Cloudflare Pages project that owns the final production URL; required only for cutover/production."
  type        = string
  default     = ""

  validation {
    condition     = var.cloudflare_production_project == "" || can(regex("^[a-z0-9][a-z0-9-]{0,57}[a-z0-9]$", var.cloudflare_production_project))
    error_message = "cloudflare_production_project must be empty or a valid Pages project slug."
  }
}

variable "cloudflare_production_url" {
  description = "Exact HTTPS Pages origin verified and rollback-protected during production cutover."
  type        = string
  default     = ""

  validation {
    condition     = var.cloudflare_production_url == "" || can(regex("^https://[a-z0-9.-]+\\.pages\\.dev$", var.cloudflare_production_url))
    error_message = "cloudflare_production_url must be empty or an HTTPS pages.dev URL."
  }
}

variable "r2_backup_enabled" {
  description = "Enable an optional Cloudflare R2 third copy after the GCS backup and isolated restore succeed."
  type        = bool
  default     = false
}

variable "r2_endpoint" {
  description = "Cloudflare R2 S3 endpoint used only for off-provider backups."
  type        = string
  default     = ""

  validation {
    condition     = var.r2_endpoint == "" || can(regex("^https://[A-Za-z0-9.-]+\\.r2\\.cloudflarestorage\\.com$", var.r2_endpoint))
    error_message = "r2_endpoint must be the account-scoped HTTPS R2 S3 endpoint."
  }
}

variable "r2_bucket" {
  description = "Existing private Cloudflare R2 bucket for daily isolated backups."
  type        = string
  default     = ""
}

variable "deletion_protection" {
  description = "Protect Cloud Run resources from accidental Terraform deletion."
  type        = bool
  default     = true
}

variable "billing_account_id" {
  description = "Billing account ID for the optional USD 1 monthly warning budget."
  type        = string
  default     = ""
  sensitive   = true
}

variable "billing_currency_code" {
  description = "Billing-account currency code used by the budget API."
  type        = string
  default     = "TWD"

  validation {
    condition     = can(regex("^[A-Z]{3}$", var.billing_currency_code))
    error_message = "billing_currency_code must be an ISO 4217 three-letter code."
  }
}

variable "monthly_budget_amount" {
  description = "Alerting amount in billing_currency_code; budgets notify but do not hard-stop resources."
  type        = number
  default     = 35

  validation {
    condition     = var.monthly_budget_amount >= 1
    error_message = "The Cloud Billing budget API requires a positive practical alert amount."
  }
}
