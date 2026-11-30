locals {
  # No private networking, so the instance has exactly one (public) IPv4 address.
  public_ip = one(linode_instance.server.ipv4)
  fqdn      = var.subdomain == "" ? var.domain : "${var.subdomain}.${var.domain}"
}

output "fqdn" {
  description = "DNS name of the instance."
  value       = local.fqdn
}

output "public_ip" {
  description = "Public IPv4 address of the tradesignals instance."
  value       = local.public_ip
}

output "instance_id" {
  description = "Linode instance ID."
  value       = linode_instance.server.id
}

output "ssh_command" {
  description = "Ready-to-run SSH command."
  value       = "ssh root@${local.fqdn}"
}

output "console_tunnel_command" {
  description = "SSH tunnel to the admin console, which listens on 127.0.0.1 on the server."
  value       = "ssh -N -L ${var.console_port}:127.0.0.1:${var.console_port} root@${local.fqdn}"
}

output "console_url" {
  description = "Admin console URL while the SSH tunnel is open."
  value       = "http://127.0.0.1:${var.console_port}"
}
