variable "tenancy_ocid" {
  type      = string
  sensitive = true
}

variable "user_ocid" {
  type      = string
  sensitive = true
}

variable "fingerprint" {
  type      = string
  sensitive = true
}

variable "private_key_path" {
  type      = string
  sensitive = true
}

variable "compartment_ocid" {
  type      = string
  sensitive = true
}

variable "region" {
  type    = string
  default = "ap-tokyo-1"
}

variable "instance_ocpus" {
  description = "Ampere A1 OCPUs. Keep within the tenancy's Always Free aggregate; a 1-OCPU shadow bootstrap is allowed when the home region has no 2-OCPU capacity."
  type        = number
  default     = 2

  validation {
    condition     = var.instance_ocpus >= 1 && var.instance_ocpus <= 4
    error_message = "instance_ocpus must remain between 1 and the Always Free aggregate limit of 4."
  }
}

variable "instance_memory_gb" {
  description = "Ampere A1 memory in GB. Production targets 12 GB; 6 GB is incident-only for acquisition and shadow validation, within the 24 GB Always Free aggregate limit."
  type        = number
  default     = 12

  validation {
    condition     = var.instance_memory_gb >= 6 && var.instance_memory_gb <= 24 && (var.instance_memory_gb != 6 || var.instance_ocpus == 1)
    error_message = "instance_memory_gb must remain between 6 and the Always Free aggregate limit of 24 GB; the 6 GB incident fallback requires exactly 1 OCPU."
  }
}

variable "instance_fault_domain" {
  description = "Optional A1 fault domain override for capacity retries inside a single-AD home region."
  type        = string
  default     = null

  validation {
    condition     = var.instance_fault_domain == null || contains(["FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3"], var.instance_fault_domain)
    error_message = "instance_fault_domain must be null or FAULT-DOMAIN-1, FAULT-DOMAIN-2, or FAULT-DOMAIN-3."
  }
}

variable "arm_image_ocid" {
  description = "Optional immutable Ubuntu ARM64 image OCID. Set this to the capacity waiter's recorded image before importing an acquired A1 instance so a newer image lookup cannot force replacement."
  type        = string
  default     = null
}

variable "x86_image_ocid" {
  description = "Optional immutable Ubuntu x86_64 image OCID for the temporary E2 capacity waiter so newer Canonical image lookups do not propose replacement."
  type        = string
  default     = null
}

variable "capacity_waiter_enabled" {
  description = "Create a temporary Always Free E2.1.Micro instance-principal controller instead of directly launching A1. It retries A1 capacity and must be removed after import."
  type        = bool
  default     = false
}

variable "ssh_public_key" {
  type      = string
  sensitive = true
}

variable "bastion_client_cidrs" {
  description = "Operator source CIDRs allowed to create Bastion sessions. Use explicit /32 or trusted network CIDRs; the world-open default is intentionally forbidden."
  type        = list(string)

  validation {
    condition = (
      length(var.bastion_client_cidrs) > 0 &&
      alltrue([for cidr in var.bastion_client_cidrs : cidr != "0.0.0.0/0" && cidr != "::/0"])
    )
    error_message = "bastion_client_cidrs must contain at least one explicit trusted CIDR and may not include 0.0.0.0/0 or ::/0."
  }
}

variable "repository_url" {
  type    = string
  default = "git@github.com:ayakasanma/twn_stock_market_analysis.git"
}
