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


variable "log_retention_days" {
  type        = number
  description = "Retention of all CloudWatch log groups; one year minimum."
  default     = 365
  validation {
    condition     = contains([365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653], var.log_retention_days)
    error_message = "Choose a supported CloudWatch retention period of at least 365 days."
  }
}

variable "kubernetes_version" {
  type        = string
  description = "Reviewed supported EKS release."
  default     = "1.33"
  validation {
    condition     = can(regex("^1\\.[0-9]{2}$", var.kubernetes_version)) && try(tonumber(split(".", var.kubernetes_version)[1]) >= 33, false)
    error_message = "Use a verified EKS version >=1.33."
  }
}

variable "kubernetes_support_end_time" {
  type        = string
  description = "Verified endOfExtendedSupportDate from live AWS; null blocks plan."
  default     = null
  validation {
    condition     = var.kubernetes_support_end_time == null ? true : can(formatdate("YYYY-MM-DD", var.kubernetes_support_end_time))
    error_message = "Supply an RFC3339 support end date verified with AWS."
  }
}

variable "enable_eks_runtime_monitoring" {
  type        = bool
  description = "Enable GuardDuty Runtime Monitoring and managed EKS agent; review recurring cost before changing."
  default     = true
}

variable "enable_cross_region_replication" {
  type        = bool
  description = "Cost opt-in: replicate all four buckets only after approving remote versioned KMS-encrypted destinations."
  default     = false
}

variable "replication_destination" {
  type        = object({ region = string, kms_key_arn = string, bucket_arns = map(string) })
  description = "Externally approved replica region, CMK and versioned destination bucket ARNs (four purpose keys)."
  default     = null
  validation {
    condition     = var.replication_destination == null ? true : (can(regex("^[a-z]{2}-[a-z]+-[0-9]+$", var.replication_destination.region)) && can(regex("^arn:aws:kms:${var.replication_destination.region}:[0-9]{12}:key/.+", var.replication_destination.kms_key_arn)) && toset(keys(var.replication_destination.bucket_arns)) == toset(["models", "backups", "artifacts", "access_logs"]) && alltrue([for arn in values(var.replication_destination.bucket_arns) : can(regex("^arn:aws:s3:::[a-z0-9.-]+$", arn))]))
    error_message = "Provide a regional KMS key and exactly models/backups/artifacts/access_logs destination bucket ARNs."
  }
}
