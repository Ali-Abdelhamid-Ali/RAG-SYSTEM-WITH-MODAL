locals {
  replica = var.replication_destination == null ? { region = "", kms_key_arn = "", bucket_arns = {} } : var.replication_destination
}
resource "aws_iam_role" "replication" {
  count              = var.enable_cross_region_replication ? 1 : 0
  name               = "${var.name}-s3-replication"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "s3.amazonaws.com" }, Action = "sts:AssumeRole", Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id }, ArnLike = { "aws:SourceArn" = [for b in local.buckets : b.arn] } } }] })
  lifecycle {
    precondition {
      condition     = var.replication_destination != null && local.replica.region != data.aws_region.this.region
      error_message = "CRR requires approved destination buckets and KMS key in a different region."
    }
    precondition {
      condition     = alltrue([for k, b in local.buckets : lookup(local.replica.bucket_arns, k, "") != b.arn])
      error_message = "A replication destination must never be the source bucket."
    }
  }
}
resource "aws_iam_role_policy" "replication" {
  count = var.enable_cross_region_replication ? 1 : 0
  role  = aws_iam_role.replication[0].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:GetReplicationConfiguration", "s3:ListBucket"], Resource = [for b in local.buckets : b.arn] },
    { Effect = "Allow", Action = ["s3:GetObjectVersionForReplication", "s3:GetObjectVersionAcl", "s3:GetObjectVersionTagging"], Resource = [for b in local.buckets : "${b.arn}/*"] },
    { Effect = "Allow", Action = ["s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"], Resource = [for arn in values(local.replica.bucket_arns) : "${arn}/*"] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = aws_kms_key.this.arn, Condition = { StringEquals = { "kms:ViaService" = "s3.${data.aws_region.this.region}.amazonaws.com" } } },
    { Effect = "Allow", Action = ["kms:Encrypt", "kms:Decrypt", "kms:GenerateDataKey"], Resource = local.replica.kms_key_arn, Condition = { StringEquals = { "kms:ViaService" = "s3.${local.replica.region}.amazonaws.com" } } }
  ] })
}
resource "aws_s3_bucket_replication_configuration" "approved" {
  for_each = var.enable_cross_region_replication ? local.buckets : {}
  bucket   = each.value.name
  role     = aws_iam_role.replication[0].arn
  rule {
    id       = "approved-cross-region-replica"
    status   = "Enabled"
    priority = 1
    filter {
      prefix = ""
    }
    delete_marker_replication {
      status = "Disabled"
    }
    source_selection_criteria {
      sse_kms_encrypted_objects {
        status = "Enabled"
      }
    }
    destination {
      bucket = lookup(local.replica.bucket_arns, each.key, "")
      encryption_configuration {
        replica_kms_key_id = local.replica.kms_key_arn
      }
    }
  }
  depends_on = [aws_iam_role_policy.replication, aws_s3_bucket_versioning.models, aws_s3_bucket_versioning.backups, aws_s3_bucket_versioning.artifacts, aws_s3_bucket_versioning.access_logs]
}
