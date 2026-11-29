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

variable "kms_key_arn" {
  type        = string
  description = "Secret and object encryption key."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.kms_key_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "buckets" {
  type        = map(object({ name = string, arn = string }))
  description = "Scoped S3 resources."
}

variable "amp_arn" {
  type        = string
  description = "AMP workspace ARN."
  validation {
    condition     = can(regex("^arn:aws:[a-z0-9-]+:.*", var.amp_arn))
    error_message = "Supply an AWS resource ARN, never a secret value."
  }
}

variable "github_repository" {
  type        = string
  description = "Exact owner/repository trusted by GitHub OIDC."
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "Use owner/repository."
  }
}

variable "ecr_arns" {
  type        = list(string)
  description = "ECR repositories allowed to release builder."
}


variable "vpc_id" {
  type        = string
  description = "VPC whose resources LBC may manage."
  validation {
    condition     = can(regex("^vpc-[a-f0-9]+$", var.vpc_id))
    error_message = "Supply the Terraform-managed resource ID."
  }
}

variable "cluster_security_group_id" {
  type        = string
  description = "Reviewed EKS node SG to which LBC may add target rules."
  validation {
    condition     = can(regex("^sg-[a-f0-9]+$", var.cluster_security_group_id))
    error_message = "Supply the Terraform-managed resource ID."
  }
}

variable "nlb_security_group_id" {
  type        = string
  description = "Reviewed private frontend SG."
  validation {
    condition     = can(regex("^sg-[a-f0-9]+$", var.nlb_security_group_id))
    error_message = "Supply the Terraform-managed resource ID."
  }
}
