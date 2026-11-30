variable "linode_token" {
  description = "Akamai/Linode personal access token with read/write scopes. Ignored when ../.linode-cli-token exists."
  type        = string
  sensitive   = true
  default     = null
}

variable "region" {
  description = "Linode region slug (e.g. de-fra-2, us-east, eu-west)."
  type        = string
  default     = "de-fra-2"
}

variable "instance_type" {
  description = "Linode plan slug. The engine is a single asyncio process; a small shared CPU plan is enough."
  type        = string
  default     = "g6-standard-1"
}

variable "root_password" {
  description = "Root password for the Linode instance. Use a strong, random value."
  type        = string
  sensitive   = true
}

variable "ssh_public_key" {
  description = "SSH public key to install on the instance (contents, not path)."
  type        = string
}

variable "operator_ipv4_cidr" {
  description = "Your public IPv4 CIDR for the SSH firewall rule (e.g. 1.2.3.4/32)."
  type        = string

  validation {
    condition     = can(cidrhost(var.operator_ipv4_cidr, 0))
    error_message = "operator_ipv4_cidr must be a valid IPv4 CIDR, for example 1.2.3.4/32."
  }
}

variable "console_port" {
  description = "Local and remote port for the admin console SSH tunnel (CONSOLE_PORT on the server)."
  type        = number
  default     = 8788
}

variable "domain" {
  description = "DNS zone managed in Linode DNS."
  type        = string
  default     = "wsze.online"
}

variable "subdomain" {
  description = "Record name for this VM inside the zone. The apex (\"\") already points to another server."
  type        = string
  default     = "tradesignals"
}
