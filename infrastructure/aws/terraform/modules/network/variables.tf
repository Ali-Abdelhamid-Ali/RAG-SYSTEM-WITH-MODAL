variable "name" {
  type        = string
  description = "Unique environment prefix."
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}$", var.name))
    error_message = "Use 3-31 lowercase letters, digits and hyphens."
  }
}

variable "connection_cidr" {
  type        = string
  description = "University proxy source allowed into the internal NLB."
  default     = "100.114.37.110/32"
  validation {
    condition     = can(cidrnetmask(var.connection_cidr)) && var.connection_cidr != "0.0.0.0/0"
    error_message = "A restricted IPv4 CIDR is required."
  }
}

