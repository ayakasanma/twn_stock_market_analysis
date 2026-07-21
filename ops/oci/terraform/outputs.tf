output "instance_id" {
  value = oci_core_instance.pipeline.id
}

output "instance_private_ip" {
  value = oci_core_instance.pipeline.private_ip
}

output "instance_public_ip_for_egress_only" {
  value = oci_core_instance.pipeline.public_ip
}

output "bastion_id" {
  value = oci_bastion_bastion.pipeline.id
}

output "bootstrap_next_step" {
  value = "Create an OCI Bastion managed-SSH session to ubuntu@${oci_core_instance.pipeline.private_ip}; public ingress is intentionally closed."
}
