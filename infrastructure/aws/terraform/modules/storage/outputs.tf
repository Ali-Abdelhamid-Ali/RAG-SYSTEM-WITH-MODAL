output "kms_key_arn" {
  description = "Shared data encryption key."
  value       = aws_kms_key.this.arn
}

output "buckets" {
  description = "Private versioned buckets."
  value       = { for k, v in local.buckets : k => v if k != "access_logs" }
}

output "efs_id" {
  description = "EFS filesystem."
  value       = aws_efs_file_system.this.id
}

output "efs_access_point_id" {
  description = "UID 10001 access point."
  value       = aws_efs_access_point.this.id
}

output "ecr_urls" {
  description = "Immutable image repositories."
  value       = { for k, v in aws_ecr_repository.this : k => v.repository_url }
}

output "ecr_arns" {
  description = "ECR release policy resources."
  value       = [for r in aws_ecr_repository.this : r.arn]
}

output "access_log_bucket_arn" {
  description = "Central private S3 server-access log destination."
  value       = aws_s3_bucket.access_logs.arn
}
