data "aws_caller_identity" "this" {}
data "aws_region" "this" {}
resource "aws_kms_key" "this" {
  description             = "Telemetry and alert encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:root" }, Action = "kms:*", Resource = "*" },
    { Effect = "Allow", Principal = { Service = ["logs.${data.aws_region.this.region}.amazonaws.com", "sns.amazonaws.com", "aps.amazonaws.com"] }, Action = ["kms:Encrypt*", "kms:Decrypt*", "kms:GenerateDataKey*", "kms:Describe*", "kms:ReEncrypt*"], Resource = "*", Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id } } }
  ] })
}
resource "aws_prometheus_workspace" "this" {
  alias       = var.name
  kms_key_arn = aws_kms_key.this.arn
}
resource "aws_cloudwatch_log_group" "this" {
  for_each          = toset(["application", "audit", "router"])
  name              = "/rag/${var.name}/${each.key}"
  retention_in_days = 90
  kms_key_id        = aws_kms_key.this.arn
}
resource "aws_sns_topic" "alerts" {
  name              = "${var.name}-alerts"
  kms_master_key_id = aws_kms_key.this.arn
}
resource "aws_guardduty_detector" "this" {
  enable = true
}
resource "aws_guardduty_detector_feature" "runtime" {
  detector_id = aws_guardduty_detector.this.id
  name        = "RUNTIME_MONITORING"
  status      = "ENABLED"
  additional_configuration {
    name   = "EKS_ADDON_MANAGEMENT"
    status = "ENABLED"
  }
}
