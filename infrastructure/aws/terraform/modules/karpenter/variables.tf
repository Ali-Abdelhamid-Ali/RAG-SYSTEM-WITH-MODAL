variable "name" {
  type        = string
  description = "Unique environment prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name))
    error_message = "Use 3-31 lowercase letters, digits and hyphens."
  }
}

variable "cluster_name" {
  type        = string
  description = "EKS name."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.cluster_name))
    error_message = "Use the provisioned EKS cluster name."
  }
}

variable "cluster_arn" {
  type        = string
  description = "EKS ARN."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.cluster_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "kms_key_arn" {
  type        = string
  description = "SQS encryption key."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.kms_key_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

