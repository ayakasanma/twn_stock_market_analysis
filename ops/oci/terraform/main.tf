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
  availability_domain = data.oci_identity_availability_domains.available.availability_domains[0].name
  fault_domain        = var.instance_fault_domain
  compartment_id      = var.compartment_ocid
  display_name        = "twn-stock-pipeline"
  shape               = "VM.Standard.A1.Flex"

  shape_config {
    ocpus         = var.instance_ocpus
    memory_in_gbs = var.instance_memory_gb
  }

  create_vnic_details {
    assign_public_ip = true
    subnet_id        = oci_core_subnet.pipeline.id
    display_name     = "twn-stock-pipeline"
    hostname_label   = "pipeline"
  }

  source_details {
    source_type             = "image"
    source_id               = data.oci_core_images.ubuntu_arm64.images[0].id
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
  availability_domain = oci_core_instance.pipeline.availability_domain
  compartment_id      = var.compartment_ocid
  display_name        = "twn-stock-data"
  size_in_gbs         = 50
}

resource "oci_core_volume_attachment" "data" {
  attachment_type = "paravirtualized"
  instance_id     = oci_core_instance.pipeline.id
  volume_id       = oci_core_volume.data.id
  display_name    = "twn-stock-data"
}

resource "oci_bastion_bastion" "pipeline" {
  bastion_type                 = "STANDARD"
  compartment_id               = var.compartment_ocid
  target_subnet_id             = oci_core_subnet.pipeline.id
  name                         = "twn-stock-admin"
  client_cidr_block_allow_list = var.bastion_client_cidrs
  max_session_ttl_in_seconds   = 10800
}
