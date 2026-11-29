locals {
  secrets    = toset(["rag-app-env", "rag-gateway-env", "rag-app-files", "rag-api-tls", "rag-gateway-files", "rag-ingress-ca", "rag-database", "rag-qdrant", "rag-scaler", "llmd-client", "router-tls"])
  identities = {
    eso            = { namespace = "external-secrets", service_account = "external-secrets" }
    weights-reader = { namespace = "rag-assistant", service_account = "medmo" }
    weights-writer = { namespace = "rag-assistant", service_account = "prepare-weights" }
    backups        = { namespace = "rag-data", service_account = "rag-backups" }
    lbc            = { namespace = "kube-system", service_account = "aws-load-balancer-controller" }
    amp            = { namespace = "monitoring", service_account = "prometheus" }
  }
  bucket_roles = {
    weights-reader = { bucket = "models", actions = ["s3:GetObject", "s3:GetObjectVersion"] }
    weights-writer = { bucket = "models", actions = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"] }
    backups        = { bucket = "backups", actions = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"] }
  }
}
resource "aws_secretsmanager_secret" "containers" {
  for_each                = local.secrets
  name                    = "rag/${each.key}"
  description             = "Container only: populate securely after bootstrap, never via Terraform."
  kms_key_id              = var.kms_key_arn
  recovery_window_in_days = 30
}
resource "aws_iam_role" "pod" {
  for_each           = local.identities
  name               = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "pods.eks.amazonaws.com" }, Action = ["sts:AssumeRole", "sts:TagSession"], Condition = { StringEquals = { "aws:RequestTag/kubernetes-namespace" = each.value.namespace, "aws:RequestTag/kubernetes-service-account" = each.value.service_account } } }] })
}
resource "aws_eks_pod_identity_association" "pod" {
  for_each        = local.identities
  cluster_name    = var.cluster_name
  namespace       = each.value.namespace
  service_account = each.value.service_account
  role_arn        = aws_iam_role.pod[each.key].arn
}
resource "aws_iam_role_policy" "eso" {
  role   = aws_iam_role.pod["eso"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"], Resource = [for s in aws_secretsmanager_secret.containers : s.arn] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn }
  ] })
}
resource "aws_iam_role_policy" "bucket" {
  for_each = local.bucket_roles
  role     = aws_iam_role.pod[each.key].id
  policy   = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation"], Resource = var.buckets[each.value.bucket].arn },
    { Effect = "Allow", Action = each.value.actions, Resource = "${var.buckets[each.value.bucket].arn}/*" },
    { Effect = "Allow", Action = each.key == "weights-reader" ? ["kms:Decrypt"] : ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn }
  ] })
}
resource "aws_iam_role_policy" "amp" {
  role   = aws_iam_role.pod["amp"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = ["aps:RemoteWrite"], Resource = var.amp_arn }] })
}
# Review against the selected LBC release IAM policy before application.
resource "aws_iam_role_policy" "lbc" {
  role   = aws_iam_role.pod["lbc"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["ec2:Describe*", "elasticloadbalancing:Describe*"], Resource = "*" },
    { Effect = "Allow", Action = ["iam:CreateServiceLinkedRole"], Resource = "*", Condition = { StringEquals = { "iam:AWSServiceName" = "elasticloadbalancing.amazonaws.com" } } },
    { Effect = "Allow", Action = ["elasticloadbalancing:CreateLoadBalancer"], Resource = "*", Condition = { StringEquals = { "elasticloadbalancing:Scheme" = "internal" } } },
    { Effect = "Allow", Action = ["elasticloadbalancing:CreateTargetGroup", "elasticloadbalancing:CreateListener", "elasticloadbalancing:DeleteListener", "elasticloadbalancing:ModifyListener", "elasticloadbalancing:AddTags", "elasticloadbalancing:RemoveTags", "elasticloadbalancing:SetSecurityGroups", "elasticloadbalancing:SetSubnets", "elasticloadbalancing:SetIpAddressType", "elasticloadbalancing:ModifyLoadBalancerAttributes", "elasticloadbalancing:ModifyTargetGroup", "elasticloadbalancing:ModifyTargetGroupAttributes", "elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets", "elasticloadbalancing:DeleteTargetGroup", "elasticloadbalancing:DeleteLoadBalancer"], Resource = "arn:aws:elasticloadbalancing:*:*:*" },
    { Effect = "Allow", Action = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress", "ec2:CreateSecurityGroup", "ec2:CreateTags", "ec2:DeleteTags", "ec2:DeleteSecurityGroup"], Resource = "*" }
  ] })
}
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}
resource "aws_iam_role" "release" {
  name               = "${var.name}-release"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Federated = aws_iam_openid_connect_provider.github.arn }, Action = "sts:AssumeRoleWithWebIdentity", Condition = { StringEquals = { "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com", "token.actions.githubusercontent.com:sub" = "repo:${var.github_repository}:environment:${var.name}" } } }] })
}
resource "aws_iam_role_policy" "release" {
  role   = aws_iam_role.release.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
    { Effect = "Allow", Action = ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], Resource = var.ecr_arns }
  ] })
}
