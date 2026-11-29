variable "name" {
  type        = string
  description = "Unique environment prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name))
    error_message = "Use 3-31 lowercase letters, digits and hyphens."
  }
}

variable "vpc_id" {
  type        = string
  description = "VPC ID."
  validation {
    condition     = can(regex("^vpc-[a-f0-9]+$", var.vpc_id))
    error_message = "Supply a VPC ID."
  }
}

variable "subnet_id" {
  type        = string
  description = "Private router subnet; one AZ for stable ENI."
  validation {
    condition     = can(regex("^subnet-[a-f0-9]+$", var.subnet_id))
    error_message = "Supply a private subnet ID."
  }
}

variable "route_table_ids" {
  type        = list(string)
  description = "Application route tables."
  validation {
    condition     = length(var.route_table_ids) == 3 && alltrue([for id in var.route_table_ids : can(regex("^rtb-[a-f0-9]+$", id))])
    error_message = "Supply the three application route table IDs."
  }
}

variable "kms_key_arn" {
  type        = string
  description = "Router disk encryption key."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.kms_key_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "mode" {
  type        = string
  description = "University connection mode."
  default     = "tailscale"
  validation {
    condition     = contains(["tailscale", "vpn"], var.mode)
    error_message = "Choose tailscale or vpn."
  }
}

variable "router_ami_id" {
  type        = string
  description = "Reviewed prebuilt AL2023 AMI with Tailscale, awscli and secondary-ENI DHCP."
  default     = null
  validation {
    condition     = var.router_ami_id == null ? true : can(regex("^ami-[a-f0-9]+$", var.router_ami_id))
    error_message = "Use a reviewed private router AMI."
  }
}

variable "tailscale_secret_arn" {
  type        = string
  description = "Existing raw Tailscale auth-key secret ARN, no value in state."
  default     = null
  validation {
    condition     = var.tailscale_secret_arn == null ? true : can(regex("^arn:aws:secretsmanager:[^:]+:[0-9]{12}:secret:.+", var.tailscale_secret_arn))
    error_message = "Supply a secret ARN or null for VPN mode."
  }
}

variable "vpn_customer_gateway_ip" {
  type        = string
  description = "Public customer VPN gateway address, only with VPN mode."
  default     = null
  validation {
    condition     = var.vpn_customer_gateway_ip == null ? true : can(cidrnetmask("${var.vpn_customer_gateway_ip}/32"))
    error_message = "Use an IPv4 gateway address or null for Tailscale."
  }
}

variable "vpn_bgp_asn" {
  type        = number
  description = "Customer gateway BGP ASN."
  default     = 65000
  validation {
    condition     = var.vpn_bgp_asn >= 64512 && var.vpn_bgp_asn <= 65534
    error_message = "Use a private 16-bit ASN."
  }
}


variable "log_retention_days" {
  type        = number
  description = "CloudWatch log retention; supported values of at least one year."
  default     = 365
  validation {
    condition     = contains([365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "Choose a supported CloudWatch retention period of at least 365 days."
  }
}
