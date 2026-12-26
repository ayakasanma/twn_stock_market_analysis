data "oci_identity_availability_domains" "available" {
  compartment_id = var.tenancy_ocid
}

data "oci_core_images" "ubuntu_arm64" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = "VM.Standard.A1.Flex"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

data "oci_core_images" "ubuntu_x86" {
  compartment_id           = var.compartment_ocid
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = "VM.Standard.E2.1.Micro"
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

locals {
  arm_image_ocid = var.arm_image_ocid != null ? var.arm_image_ocid : data.oci_core_images.ubuntu_arm64.images[0].id
  x86_image_ocid = var.x86_image_ocid != null ? var.x86_image_ocid : data.oci_core_images.ubuntu_x86.images[0].id
}

resource "oci_core_vcn" "pipeline" {
  compartment_id = var.compartment_ocid
  cidr_blocks    = ["10.42.0.0/16"]
  display_name   = "twn-stock-pipeline"
  dns_label      = "twnstock"
}

resource "oci_core_internet_gateway" "pipeline" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.pipeline.id
  display_name   = "twn-stock-egress"
  enabled        = true
}

resource "oci_core_route_table" "pipeline" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.pipeline.id
  display_name   = "twn-stock-public-egress"

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.pipeline.id
  }
}

resource "oci_core_security_list" "pipeline" {
  compartment_id = var.compartment_ocid
  vcn_id         = oci_core_vcn.pipeline.id
  display_name   = "twn-stock-no-public-ingress"

  egress_security_rules {
    destination = "0.0.0.0/0"
    protocol    = "all"
  }

  # OCI Bastion's private endpoint is inside this VCN.  There is deliberately
  # no Internet-source ingress rule even though the VM has outbound public IP.
  ingress_security_rules {
    source   = "10.42.0.0/16"
    protocol = "6"
    tcp_options {
      min = 22
      max = 22
    }
  }
}

resource "oci_core_subnet" "pipeline" {
  compartment_id             = var.compartment_ocid
  vcn_id                     = oci_core_vcn.pipeline.id
  cidr_block                 = "10.42.1.0/24"
  display_name               = "twn-stock-host"
  dns_label                  = "host"
  prohibit_public_ip_on_vnic = false
  route_table_id             = oci_core_route_table.pipeline.id
  security_list_ids          = [oci_core_security_list.pipeline.id]
}

resource "oci_core_instance" "pipeline" {
  count = var.capacity_waiter_enabled ? 0 : 1

  availability_domain = data.oci_identity_availability_domains.available.availability_domains[0].name
  fault_domain        = var.instance_fault_domain
  compartment_id      = var.compartment_ocid
  display_name        = "twn-stock-pipeline"
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = var.instance_ocpus
    memory_in_gbs = var.instance_memory_gb
  }

  agent_config {
    plugins_config {
      desired_state = "ENABLED"
      name          = "Bastion"
    }
  }

  create_vnic_details {
    assign_public_ip = true
    subnet_id        = oci_core_subnet.pipeline.id
    display_name     = "twn-stock-pipeline"
    hostname_label   = "pipeline"
  }

  source_details {
    source_type             = "image"
    source_id               = local.arm_image_ocid
    boot_volume_size_in_gbs = 50
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_key
    user_data = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", {
      repository_url = var.repository_url
    }))
  }

  freeform_tags = {
    workload = "twn-stock-pipeline"
    cost     = "always-free-only"
  }
}

resource "oci_core_volume" "data" {
  count = var.capacity_waiter_enabled ? 0 : 1

  availability_domain = oci_core_instance.pipeline[0].availability_domain
  compartment_id      = var.compartment_ocid
  display_name        = "twn-stock-data"
  size_in_gbs         = 50
}

resource "oci_core_volume_attachment" "data" {
  count = var.capacity_waiter_enabled ? 0 : 1

  attachment_type = "paravirtualized"
  instance_id     = oci_core_instance.pipeline[0].id
  volume_id       = oci_core_volume.data[0].id
  device          = "/dev/oracleoci/oraclevdb"
  display_name    = "twn-stock-data"
}

resource "oci_core_instance" "capacity_waiter" {
  count = var.capacity_waiter_enabled ? 1 : 0

  availability_domain = data.oci_identity_availability_domains.available.availability_domains[0].name
  compartment_id      = var.compartment_ocid
  display_name        = "twn-stock-capacity-waiter"
  shape               = "VM.Standard.E2.1.Micro"

  agent_config {
    plugins_config {
      desired_state = "ENABLED"
      name          = "Bastion"
    }
  }

  create_vnic_details {
    assign_public_ip = true
    subnet_id        = oci_core_subnet.pipeline.id
    display_name     = "twn-stock-capacity-waiter"
    hostname_label   = "capacity-waiter"
  }

  source_details {
    source_type             = "image"
    source_id               = local.x86_image_ocid
    boot_volume_size_in_gbs = 50
  }

  lifecycle {
    ignore_changes = [source_details[0].source_id]
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_key
    user_data = base64encode(templatefile("${path.module}/capacity-waiter-cloud-init.yaml.tftpl", {
      availability_domain   = data.oci_identity_availability_domains.available.availability_domains[0].name
      compartment_ocid      = var.compartment_ocid
      region                = var.region
      subnet_ocid           = oci_core_subnet.pipeline.id
      arm_image_ocid        = local.arm_image_ocid
      target_ocpus          = var.instance_ocpus
      target_memory_gb      = var.instance_memory_gb
      retry_script_gzip_b64 = base64gzip(replace(file("${path.module}/capacity-waiter-retry.sh"), "\r\n", "\n"))
      target_metadata_json = jsonencode({
        ssh_authorized_keys = var.ssh_public_key
        user_data = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", {
          repository_url = var.repository_url
        }))
      })
    }))
  }

  freeform_tags = {
    workload = "twn-stock-capacity-waiter"
    cost     = "always-free-temporary"
  }
}

resource "oci_identity_dynamic_group" "capacity_waiter" {
  count = var.capacity_waiter_enabled ? 1 : 0

  compartment_id = var.tenancy_ocid
  name           = "twn-stock-capacity-waiter"
  description    = "Temporary instance principal used only to launch the Always Free A1 shadow host and its data volume."
  matching_rule  = "instance.id = '${oci_core_instance.capacity_waiter[0].id}'"
}

resource "oci_identity_policy" "capacity_waiter" {
  count = var.capacity_waiter_enabled ? 1 : 0

  compartment_id = var.tenancy_ocid
  name           = "twn-stock-capacity-waiter"
  description    = "Temporary principal policy for the A1 capacity waiter; remove after import."
  statements = [
    "Allow dynamic-group ${oci_identity_dynamic_group.capacity_waiter[0].name} to manage instance-family in compartment id ${var.compartment_ocid}",
    "Allow dynamic-group ${oci_identity_dynamic_group.capacity_waiter[0].name} to manage volume-family in compartment id ${var.compartment_ocid}",
    "Allow dynamic-group ${oci_identity_dynamic_group.capacity_waiter[0].name} to use virtual-network-family in compartment id ${var.compartment_ocid}",
  ]
}

resource "oci_bastion_bastion" "pipeline" {
  bastion_type                 = "STANDARD"
  compartment_id               = var.compartment_ocid
  target_subnet_id             = oci_core_subnet.pipeline.id
  name                         = "twn-stock-admin"
  client_cidr_block_allow_list = var.bastion_client_cidrs
  max_session_ttl_in_seconds   = 10800
}
