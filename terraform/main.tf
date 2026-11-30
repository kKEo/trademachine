terraform {
  required_version = ">= 1.5.0"

  required_providers {
    linode = {
      source  = "linode/linode"
      version = "~> 3.10"
    }
  }
}

locals {
  # ../.linode-cli-token (gitignored) wins over var.linode_token when it exists.
  token_file   = "${path.module}/../.linode-cli-token"
  linode_token = fileexists(local.token_file) ? trimspace(file(local.token_file)) : var.linode_token
}

provider "linode" {
  token = local.linode_token
}

# ── SSH Key ────────────────────────────────────────────────────────────────────
resource "linode_sshkey" "deployer" {
  label   = "tradesignals-deployer"
  ssh_key = var.ssh_public_key
}

# ── Instance ───────────────────────────────────────────────────────────────────
resource "linode_instance" "server" {
  label           = "tradesignals"
  region          = var.region
  type            = var.instance_type
  image           = "linode/ubuntu24.04"
  root_pass       = var.root_password
  authorized_keys = [linode_sshkey.deployer.ssh_key]

  tags = ["tradesignals", "trading", "paper"]
}

# ── Firewall ───────────────────────────────────────────────────────────────────
# The engine only makes outbound connections (Alpaca, XTB). The admin console
# binds to 127.0.0.1 on the server and is reached through an SSH tunnel, so SSH
# is the only inbound port. Do not open the console port here.
resource "linode_firewall" "server" {
  label = "tradesignals-fw"

  # SSH — restricted to operator IP
  inbound {
    label    = "allow-ssh"
    action   = "ACCEPT"
    protocol = "TCP"
    ports    = "22"
    ipv4     = [var.operator_ipv4_cidr]
  }

  inbound_policy  = "DROP"
  outbound_policy = "ACCEPT"

  linodes = [linode_instance.server.id]
}

# ── DNS ────────────────────────────────────────────────────────────────────────
# The zone already exists in Linode DNS (nameservers ns1-5.linode.com); Terraform
# only adds this VM's record and leaves the zone's other records alone.
data "linode_domain" "zone" {
  domain = var.domain
}

resource "linode_domain_record" "server" {
  domain_id   = data.linode_domain.zone.id
  record_type = "A"
  name        = var.subdomain
  target      = local.public_ip
  ttl_sec     = 300
}
