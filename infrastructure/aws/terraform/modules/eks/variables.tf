variable "name" {
  type        = string
  description = "Unique environment prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name))
    error_message = "Use 3-31 lowercase letters, digits and hyphens."
  }
}

variable "subnet_ids" {
  type        = list(string)
  description = "Control plane subnets."
  validation {
    condition     = length(var.subnet_ids) == 3 && alltrue([for id in var.subnet_ids : can(regex("^subnet-[a-f0-9]+$", id))])
    error_message = "Supply exactly three private subnet IDs."
  }
}

variable "node_subnet_ids" {
  type        = list(string)
  description = "Private system node subnets."
  validation {
    condition     = length(var.node_subnet_ids) == 3 && alltrue([for id in var.node_subnet_ids : can(regex("^subnet-[a-f0-9]+$", id))])
    error_message = "Supply exactly three private subnet IDs."
  }
}

variable "kms_key_arn" {
  type        = string
  description = "Cluster encryption key."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.kms_key_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "admin_role_arn" {
  type        = string
  description = "Human or federated bootstrap role, never an IAM user."
  validation {
    condition     = can(regex("^arn:aws:iam::[0-9]{12}:role/.+", var.admin_role_arn))
    error_message = "Supply a federated IAM role ARN."
  }
}

variable "addon_versions" {
  type        = map(string)
  description = "Exact reviewed EKS add-on versions; no most_recent discovery."
  validation {
    condition     = alltrue([for v in values(var.addon_versions) : can(regex("^v[0-9].*-eksbuild\\.[0-9]+$", v))])
    error_message = "Pin reviewed vX.Y.Z-eksbuild.N versions."
  }
}

variable "enable_mountpoint" {
  type        = bool
  description = "Enable optional Mountpoint S3 CSI."
  default     = false
}


variable "models_bucket_arn" {
  type        = string
  description = "Read-only model bucket for optional Mountpoint CSI Pod Identity."
  validation {
    condition     = can(regex("^arn:aws:s3:::[a-z0-9.-]+$", var.models_bucket_arn))
    error_message = "Supply a model bucket ARN."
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

variable "kubernetes_version" {
  type        = string
  description = "EKS version chosen from the live AWS supported-version list."
  default     = "1.33"
  validation {
    condition     = can(regex("^1\\.[0-9]{2}$", var.kubernetes_version)) && try(tonumber(split(".", var.kubernetes_version)[1]) >= 33, false)
    error_message = "Choose an AWS-supported EKS version >=1.33; record its support end time."
  }
}

variable "kubernetes_support_end_time" {
  type        = string
  description = "AWS-confirmed end of EXTENDED support, RFC3339; required before plan."
  default     = null
  validation {
    condition     = var.kubernetes_support_end_time == null ? true : can(formatdate("YYYY-MM-DD", var.kubernetes_support_end_time))
    error_message = "Supply the support end timestamp from the live AWS EKS version catalog."
  }
}
