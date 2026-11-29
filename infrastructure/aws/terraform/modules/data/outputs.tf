output "mariadb_endpoint" {
  description = "TLS endpoint; use this hostname in DSNs for certificate verification."
  value       = aws_db_instance.this.address
}

output "valkey_endpoint" {
  description = "TLS endpoint; use rediss and secret AUTH."
  value       = aws_cloudformation_stack.valkey.outputs["PrimaryEndpoint"]
}

output "master_secret_arn" {
  description = "RDS-managed administrator secret ARN, never its value."
  value       = aws_db_instance.this.master_user_secret[0].secret_arn
}
