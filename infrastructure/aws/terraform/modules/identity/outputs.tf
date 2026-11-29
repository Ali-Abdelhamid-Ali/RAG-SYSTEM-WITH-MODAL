output "secret_arns" {
  description = "Empty secret containers; no secret values."
  value       = { for k, v in aws_secretsmanager_secret.containers : k => v.arn }
}

output "role_arns" {
  description = "Pod Identity roles."
  value       = { for k, v in aws_iam_role.pod : k => v.arn }
}

output "release_role_arn" {
  description = "OIDC build/push identity with no deployment grants."
  value       = aws_iam_role.release.arn
}
