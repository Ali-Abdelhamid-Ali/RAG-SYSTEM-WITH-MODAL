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


variable "s3_noncurrent_retention_days" {
  type        = number
  description = "Keep noncurrent object versions for at least one year."
  default     = 365
  validation {
    condition     = var.s3_noncurrent_retention_days >= 365 && floor(var.s3_noncurrent_retention_days) == var.s3_noncurrent_retention_days
    error_message = "Use an integer retention of at least 365 days."
  }
}

variable "s3_access_log_retention_days" {
  type        = number
  description = "Retention of access logs, at least one year."
  default     = 365
  validation {
    condition     = var.s3_access_log_retention_days >= 365 && floor(var.s3_access_log_retention_days) == var.s3_access_log_retention_days
    error_message = "Use an integer retention of at least 365 days."
  }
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
