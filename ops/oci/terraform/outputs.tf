output "instance_id" {
  value = try(oci_core_instance.pipeline[0].id, null)
}

output "instance_private_ip" {
  value = try(oci_core_instance.pipeline[0].private_ip, null)
}

output "instance_public_ip_for_egress_only" {
  value = try(oci_core_instance.pipeline[0].public_ip, null)
}

output "bastion_id" {
  value = oci_bastion_bastion.pipeline.id
}

output "bootstrap_next_step" {
  value = var.capacity_waiter_enabled ? "Capacity waiter active. After it launches twn-stock-pipeline and twn-stock-data, disable the waiter, import the three resources, then continue bootstrap." : "Create an OCI Bastion managed-SSH session to ubuntu@${oci_core_instance.pipeline[0].private_ip}; public ingress is intentionally closed."
}

output "capacity_waiter_instance_id" {
  value = try(oci_core_instance.capacity_waiter[0].id, null)
}
