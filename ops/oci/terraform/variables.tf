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

variable "ssh_public_key" {
  type      = string
  sensitive = true
}

variable "bastion_client_cidrs" {
  description = "Operator source CIDRs allowed to create Bastion sessions. Narrow after bootstrap."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "repository_url" {
  type    = string
  default = "git@github.com:ayakasanma/twn_stock_market_analysis.git"
}
