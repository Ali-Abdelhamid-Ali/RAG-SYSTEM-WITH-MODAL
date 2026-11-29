data "aws_caller_identity" "this" {}
data "aws_region" "this" {}
resource "aws_kms_key" "this" {
  description             = "Telemetry and alert encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:root" }, Action = "kms:*", Resource = "*" },
    { Effect = "Allow", Principal = { Service = ["logs.${data.aws_region.this.region}.amazonaws.com", "sns.amazonaws.com", "aps.amazonaws.com", "cloudformation.amazonaws.com"] }, Action = ["kms:Encrypt*", "kms:Decrypt*", "kms:GenerateDataKey*", "kms:Describe*", "kms:ReEncrypt*"], Resource = "*", Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id } } }
  ] })
}
resource "aws_prometheus_workspace" "this" {
  alias       = var.name
  kms_key_arn = aws_kms_key.this.arn
}
resource "aws_cloudwatch_log_group" "this" {
  for_each          = toset(["application", "audit", "router"])
  name              = "/rag/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.this.arn
}
resource "aws_sns_topic" "alerts" {
  name              = "${var.name}-alerts"
  kms_master_key_id = aws_kms_key.this.arn
}
resource "aws_guardduty_detector" "this" {
  #checkov:skip=CKV2_AWS_3:Legacy detector datasources check; equivalent protections are explicitly enabled using current aws_guardduty_detector_feature APIs below. This stack manages a single account, not AWS Organizations.
  enable = true
}
resource "aws_guardduty_detector_feature" "data_protection" {
  for_each    = toset(["S3_DATA_EVENTS", "EKS_AUDIT_LOGS", "EBS_MALWARE_PROTECTION"])
  detector_id = aws_guardduty_detector.this.id
  name        = each.key
  status      = "ENABLED"
}
resource "aws_guardduty_detector_feature" "runtime" {
  detector_id = aws_guardduty_detector.this.id
  name        = "RUNTIME_MONITORING"
  status      = var.enable_eks_runtime_monitoring ? "ENABLED" : "DISABLED"
  additional_configuration {
    name   = "EKS_ADDON_MANAGEMENT"
    status = var.enable_eks_runtime_monitoring ? "ENABLED" : "DISABLED"
  }
}

resource "aws_sns_topic_policy" "cloudformation" {
  arn = aws_sns_topic.alerts.arn
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Sid = "AccountTopicAdministration", Effect = "Allow", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:root" }, Action = ["sns:GetTopicAttributes", "sns:SetTopicAttributes", "sns:AddPermission", "sns:RemovePermission", "sns:DeleteTopic", "sns:Subscribe", "sns:ListSubscriptionsByTopic", "sns:Publish"], Resource = aws_sns_topic.alerts.arn },
    { Sid = "ValkeyStackEvents", Effect = "Allow", Principal = { Service = "cloudformation.amazonaws.com" }, Action = ["sns:Publish"], Resource = aws_sns_topic.alerts.arn, Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id }, ArnLike = { "aws:SourceArn" = "arn:aws:cloudformation:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:stack/${var.name}-valkey/*" } } }
  ] })
}
