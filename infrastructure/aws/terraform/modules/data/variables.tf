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

variable "subnet_ids" {
  type        = list(string)
  description = "Isolated data subnets."
  validation {
    condition     = length(var.subnet_ids) == 3 && alltrue([for id in var.subnet_ids : can(regex("^subnet-[a-f0-9]+$", id))])
    error_message = "Supply exactly three private subnet IDs."
  }
}

variable "kms_key_arn" {
  type        = string
  description = "Data encryption key."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.kms_key_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "valkey_auth_secret_arn" {
  type        = string
  description = "Existing JSON secret with auth_token; only the service reads its value."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.valkey_auth_secret_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

