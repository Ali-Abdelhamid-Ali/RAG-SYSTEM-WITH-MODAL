variable "name" {
  type        = string
  description = "Unique environment prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name))
    error_message = "Use 3-31 lowercase letters, digits and hyphens."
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

variable "enable_eks_runtime_monitoring" {
  type        = bool
  description = "Enable GuardDuty Runtime Monitoring and managed EKS agent; review recurring cost before changing."
  default     = true
}
