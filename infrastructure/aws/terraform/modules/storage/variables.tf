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
  description = "Private EFS mount target subnets."
  validation {
    condition     = length(var.subnet_ids) == 3 && alltrue([for id in var.subnet_ids : can(regex("^subnet-[a-f0-9]+$", id))])
    error_message = "Supply exactly three private subnet IDs."
  }
}

