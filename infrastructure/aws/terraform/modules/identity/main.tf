locals {
  secrets = toset(["rag-app-env", "rag-gateway-env", "rag-app-files", "rag-api-tls", "rag-gateway-files", "rag-ingress-ca", "rag-database", "rag-qdrant", "rag-scaler", "llmd-client", "router-tls"])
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
  #checkov:skip=CKV2_AWS_57:Empty containers only; operators populate and rotate certificates and credentials outside Terraform. No SecretVersion or rotation Lambda is owned by this stack.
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
  role = aws_iam_role.pod["eso"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"], Resource = [for s in aws_secretsmanager_secret.containers : s.arn] },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn }
  ] })
}
resource "aws_iam_role_policy" "bucket" {
  for_each = local.bucket_roles
  role     = aws_iam_role.pod[each.key].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation"], Resource = var.buckets[each.value.bucket].arn },
    { Effect = "Allow", Action = each.value.actions, Resource = "${var.buckets[each.value.bucket].arn}/*" },
    { Effect = "Allow", Action = each.key == "weights-reader" ? ["kms:Decrypt"] : ["kms:Decrypt", "kms:GenerateDataKey"], Resource = var.kms_key_arn }
  ] })
}
resource "aws_iam_role_policy" "amp" {
  role   = aws_iam_role.pod["amp"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = ["aps:RemoteWrite"], Resource = var.amp_arn }] })
}
# Discovery APIs have no resource-level IAM support. Every write below has scoped ARNs and conditions.
data "aws_caller_identity" "this" {}
data "aws_region" "this" {}
locals {
  lbc_ec2_prefix = "arn:aws:ec2:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}"
  lbc_elb_prefix = "arn:aws:elasticloadbalancing:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}"
  lbc_vpc_arn    = "arn:aws:ec2:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:vpc/${var.vpc_id}"
}
resource "aws_iam_role_policy" "lbc" {
  role = aws_iam_role.pod["lbc"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    {
      Sid       = "RegionalDiscovery"
      Effect    = "Allow"
      Action    = ["ec2:DescribeAccountAttributes", "ec2:DescribeAddresses", "ec2:DescribeAvailabilityZones", "ec2:DescribeInstances", "ec2:DescribeInstanceTypes", "ec2:DescribeInternetGateways", "ec2:DescribeNetworkInterfaces", "ec2:DescribeRouteTables", "ec2:DescribeSecurityGroups", "ec2:DescribeSubnets", "ec2:DescribeTags", "ec2:DescribeVpcs", "ec2:DescribeVpcPeeringConnections", "elasticloadbalancing:DescribeLoadBalancers", "elasticloadbalancing:DescribeLoadBalancerAttributes", "elasticloadbalancing:DescribeListeners", "elasticloadbalancing:DescribeListenerAttributes", "elasticloadbalancing:DescribeTargetGroups", "elasticloadbalancing:DescribeTargetGroupAttributes", "elasticloadbalancing:DescribeTargetHealth", "elasticloadbalancing:DescribeTags"]
      Resource  = "*"
      Condition = { StringEquals = { "aws:RequestedRegion" = data.aws_region.this.region } }
    },
    {
      Sid       = "ServiceLinkedRole"
      Effect    = "Allow"
      Action    = ["iam:CreateServiceLinkedRole"]
      Resource  = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:role/aws-service-role/elasticloadbalancing.amazonaws.com/AWSServiceRoleForElasticLoadBalancing"
      Condition = { StringEquals = { "iam:AWSServiceName" = "elasticloadbalancing.amazonaws.com" } }
    },
    {
      Sid       = "CreateInternalNLB"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:CreateLoadBalancer"]
      Resource  = "${local.lbc_elb_prefix}:loadbalancer/net/${var.cluster_name}-api/*"
      Condition = { StringEquals = { "elasticloadbalancing:Scheme" = "internal", "aws:RequestTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "CreateClusterTargetGroup"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:CreateTargetGroup"]
      Resource  = "${local.lbc_elb_prefix}:targetgroup/*/*"
      Condition = { StringEquals = { "aws:RequestTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "ManageOwnedNLBAndTargets"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:DeleteLoadBalancer", "elasticloadbalancing:DeleteTargetGroup", "elasticloadbalancing:SetSecurityGroups", "elasticloadbalancing:SetSubnets", "elasticloadbalancing:SetIpAddressType", "elasticloadbalancing:ModifyLoadBalancerAttributes", "elasticloadbalancing:ModifyTargetGroup", "elasticloadbalancing:ModifyTargetGroupAttributes", "elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets"]
      Resource  = ["${local.lbc_elb_prefix}:loadbalancer/net/${var.cluster_name}-api/*", "${local.lbc_elb_prefix}:targetgroup/*/*"]
      Condition = { StringEquals = { "aws:ResourceTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "NLBListeners"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:CreateListener", "elasticloadbalancing:DeleteListener", "elasticloadbalancing:ModifyListener", "elasticloadbalancing:ModifyListenerAttributes"]
      Resource  = ["${local.lbc_elb_prefix}:loadbalancer/net/${var.cluster_name}-api/*", "${local.lbc_elb_prefix}:listener/net/${var.cluster_name}-api/*/*"]
      Condition = { StringEquals = { "aws:RequestedRegion" = data.aws_region.this.region } }
    },
    {
      Sid       = "TagClusterELBResources"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:AddTags"]
      Resource  = ["${local.lbc_elb_prefix}:loadbalancer/net/${var.cluster_name}-api/*", "${local.lbc_elb_prefix}:targetgroup/*/*", "${local.lbc_elb_prefix}:listener/net/${var.cluster_name}-api/*/*"]
      Condition = { StringEquals = { "aws:RequestTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "UntagOwnedELBResources"
      Effect    = "Allow"
      Action    = ["elasticloadbalancing:RemoveTags"]
      Resource  = ["${local.lbc_elb_prefix}:loadbalancer/net/${var.cluster_name}-api/*", "${local.lbc_elb_prefix}:targetgroup/*/*", "${local.lbc_elb_prefix}:listener/net/${var.cluster_name}-api/*/*"]
      Condition = { StringEquals = { "aws:ResourceTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "CreateBackendGroupInClusterVPC"
      Effect    = "Allow"
      Action    = ["ec2:CreateSecurityGroup"]
      Resource  = [local.lbc_vpc_arn, "${local.lbc_ec2_prefix}:security-group/*"]
      Condition = { ArnEquals = { "ec2:Vpc" = local.lbc_vpc_arn } }
    },
    {
      Sid       = "TagNewBackendGroup"
      Effect    = "Allow"
      Action    = ["ec2:CreateTags"]
      Resource  = "${local.lbc_ec2_prefix}:security-group/*"
      Condition = { StringEquals = { "ec2:CreateAction" = "CreateSecurityGroup", "aws:RequestTag/elbv2.k8s.aws/cluster" = var.cluster_name } }
    },
    {
      Sid       = "OwnedBackendGroups"
      Effect    = "Allow"
      Action    = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress", "ec2:DeleteSecurityGroup", "ec2:CreateTags", "ec2:DeleteTags"]
      Resource  = "${local.lbc_ec2_prefix}:security-group/*"
      Condition = { StringEquals = { "aws:ResourceTag/elbv2.k8s.aws/cluster" = var.cluster_name }, ArnEquals = { "ec2:Vpc" = local.lbc_vpc_arn } }
    },
    {
      Sid       = "ReviewedNodeAndFrontendGroups"
      Effect    = "Allow"
      Action    = ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
      Resource  = ["${local.lbc_ec2_prefix}:security-group/${var.cluster_security_group_id}", "${local.lbc_ec2_prefix}:security-group/${var.nlb_security_group_id}"]
      Condition = { ArnEquals = { "ec2:Vpc" = local.lbc_vpc_arn } }
    }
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
  role = aws_iam_role.release.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
    { Effect = "Allow", Action = ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], Resource = var.ecr_arns }
  ] })
}
