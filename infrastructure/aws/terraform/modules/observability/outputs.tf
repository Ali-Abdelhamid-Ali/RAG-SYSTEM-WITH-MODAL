output "amp_arn" {
  description = "AMP IAM resource."
  value       = aws_prometheus_workspace.this.arn
}

output "amp_endpoint" {
  description = "Optional remote-write endpoint."
  value       = aws_prometheus_workspace.this.prometheus_endpoint
}

output "alerts_topic_arn" {
  description = "Encrypted alerts topic; recipients configured by owner."
  value       = aws_sns_topic.alerts.arn
  depends_on  = [aws_sns_topic_policy.cloudformation]
}
