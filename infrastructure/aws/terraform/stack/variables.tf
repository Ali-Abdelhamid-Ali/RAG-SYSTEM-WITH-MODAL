variable "environment" {
  type        = string
  description = "Deployment environment."
  default     = "staging"
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "Choose staging or prod."
  }
}

variable "region" {
  type        = string
  description = "AWS region with three AZs and g6e offerings."
  default     = "eu-central-1"
  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]+-[0-9]+$", var.region))
    error_message = "Use a standard AWS region name."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "Federated EKS administrator role."
  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:role/.+", var.admin_role_arn))
    error_message = "Supply an IAM role ARN."
  }
}

variable "github_repository" {
  type        = string
  description = "Repository granted ECR release access."
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "Use owner/repository."
  }
}

variable "addon_versions" {
  type        = map(string)
  description = "Exact reviewed EKS versions; deliberately no unverified defaults."
}

variable "connection_cidr" {
  type        = string
  description = "University proxy CIDR allowed by NLB."
  default     = "100.114.37.110/32"
  validation {
    condition     = can(cidrnetmask(var.connection_cidr)) && var.connection_cidr != "0.0.0.0/0"
    error_message = "Restrict ingress to university proxy."
  }
}

variable "connectivity_mode" {
  type        = string
  description = "Tailscale default or VPN alternative."
  default     = "tailscale"
  validation {
    condition     = contains(["tailscale", "vpn"], var.connectivity_mode)
    error_message = "Choose tailscale or vpn."
  }
}

variable "router_ami_id" {
  type        = string
  description = "Reviewed Tailscale prebuilt router AMI."
  default     = null
  validation {
    condition     = var.router_ami_id == null ? true : can(regex("^ami-[a-f0-9]+$", var.router_ami_id))
    error_message = "Supply a reviewed AMI ID or null for VPN."
  }
}

variable "tailscale_secret_arn" {
  type        = string
  description = "Existing raw auth key ARN; secret value is never an input."
  default     = null
  validation {
    condition     = var.tailscale_secret_arn == null ? true : can(regex("^arn:aws:secretsmanager:[^:]+:[0-9]{12}:secret:.+", var.tailscale_secret_arn))
    error_message = "Supply a secret ARN or null for VPN mode."
  }
}

variable "valkey_auth_secret_arn" {
  type        = string
  description = "Existing JSON auth_token secret ARN for CloudFormation. Resolution is server-side."
  validation {
    condition     = can(regex("^arn:aws:secretsmanager:[^:]+:[0-9]{12}:secret:.+", var.valkey_auth_secret_arn))
    error_message = "Supply a Secrets Manager ARN, never an auth token."
  }
}

variable "vpn_customer_gateway_ip" {
  type        = string
  description = "University public VPN gateway IP for VPN mode."
  default     = null
  validation {
    condition     = var.vpn_customer_gateway_ip == null ? true : can(cidrnetmask("${var.vpn_customer_gateway_ip}/32"))
    error_message = "Use an IPv4 gateway address or null for Tailscale."
  }
}

variable "enable_mountpoint" {
  type        = bool
  description = "Optional Mountpoint S3 CSI add-on."
  default     = false
}

