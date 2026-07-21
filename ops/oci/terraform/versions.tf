terraform {
  required_version = ">= 1.12.0"

  # Supply bucket/namespace/key/region from the ignored backend.hcl.  The OCI
  # native backend provides Object Storage versioning plus state locking.
  backend "oci" {}

  required_providers {
    oci = {
      source  = "oracle/oci"
      version = "~> 7.0"
    }
  }
}

provider "oci" {
  tenancy_ocid     = var.tenancy_ocid
  user_ocid        = var.user_ocid
  fingerprint      = var.fingerprint
  private_key_path = var.private_key_path
  region           = var.region
}
