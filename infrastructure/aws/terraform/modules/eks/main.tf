locals {
  addon_policies = merge({
    "vpc-cni"            = { service_account = "aws-node", policy = "AmazonEKS_CNI_Policy" }
    "aws-ebs-csi-driver" = { service_account = "ebs-csi-controller-sa", policy = "service-role/AmazonEBSCSIDriverPolicy" }
    "aws-efs-csi-driver" = { service_account = "efs-csi-controller-sa", policy = "service-role/AmazonEFSCSIDriverPolicy" }
  }, var.enable_mountpoint ? { "aws-mountpoint-s3-csi-driver" = { service_account = "s3-csi-driver-sa", policy = null } } : {})
  addon_names = setunion(toset(["vpc-cni", "coredns", "kube-proxy", "aws-ebs-csi-driver", "aws-efs-csi-driver", "eks-pod-identity-agent", "snapshot-controller"]), var.enable_mountpoint ? toset(["aws-mountpoint-s3-csi-driver"]) : toset([]))
}
resource "aws_iam_role" "cluster" {
  name               = "${var.name}-eks"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "eks.amazonaws.com" }, Action = "sts:AssumeRole" }] })
}
resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}
resource "aws_eks_cluster" "this" {
  #checkov:skip=CKV_AWS_339:Checkov 3.2.0 predates EKS 1.33; EXTENDED support is explicit and the precondition below requires a future AWS-confirmed support end timestamp before plan.
  name     = var.name
  version  = var.kubernetes_version
  role_arn = aws_iam_role.cluster.arn
  vpc_config {
    subnet_ids              = var.subnet_ids
    endpoint_private_access = true
    endpoint_public_access  = false
  }
  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false
  }
  encryption_config {
    resources = ["secrets"]
    provider {
      key_arn = var.kms_key_arn
    }
  }
  upgrade_policy {
    support_type = "EXTENDED"
  }
  lifecycle {
    precondition {
      condition     = var.kubernetes_support_end_time == null ? false : timecmp(plantimestamp(), var.kubernetes_support_end_time) < 0
      error_message = "Verify this EKS version with AWS describe-cluster-versions and provide its future endOfExtendedSupportDate before plan."
    }
  }
  enabled_cluster_log_types = ["api", "audit", "authenticator", "controllerManager", "scheduler"]
  depends_on                = [aws_iam_role_policy_attachment.cluster, aws_cloudwatch_log_group.cluster]
}
resource "aws_cloudwatch_log_group" "cluster" {
  name              = "/aws/eks/${var.name}/cluster"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.logs.arn
}
data "aws_region" "this" {}
data "aws_caller_identity" "this" {}
resource "aws_kms_key" "logs" {
  description             = "EKS control plane log encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:root" }, Action = "kms:*", Resource = "*" },
    { Effect = "Allow", Principal = { Service = "logs.${data.aws_region.this.region}.amazonaws.com" }, Action = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"], Resource = "*", Condition = { ArnLike = { "kms:EncryptionContext:aws:logs:arn" = "arn:aws:logs:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:log-group:/aws/eks/${var.name}/cluster" } } }
  ] })
}
resource "aws_eks_access_entry" "admin" {
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = var.admin_role_arn
  type          = "STANDARD"
}
resource "aws_eks_access_policy_association" "admin" {
  cluster_name  = aws_eks_cluster.this.name
  principal_arn = aws_eks_access_entry.admin.principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  access_scope {
    type = "cluster"
  }
}
resource "aws_iam_role" "nodes" {
  name               = "${var.name}-system"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }] })
}
resource "aws_iam_role_policy_attachment" "nodes" {
  for_each   = toset(["AmazonEKSWorkerNodePolicy", "AmazonEC2ContainerRegistryPullOnly", "AmazonSSMManagedInstanceCore"])
  role       = aws_iam_role.nodes.name
  policy_arn = "arn:aws:iam::aws:policy/${each.key}"
}
resource "aws_launch_template" "system" {
  name_prefix = "${var.name}-system-"
  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      encrypted             = true
      kms_key_id            = var.kms_key_arn
      volume_type           = "gp3"
      volume_size           = 4
      delete_on_termination = true
    }
  }
  block_device_mappings {
    device_name = "/dev/xvdb"
    ebs {
      encrypted             = true
      kms_key_id            = var.kms_key_arn
      volume_type           = "gp3"
      volume_size           = 80
      delete_on_termination = true
    }
  }
}
resource "aws_eks_node_group" "system" {
  cluster_name    = aws_eks_cluster.this.name
  node_group_name = "system"
  node_role_arn   = aws_iam_role.nodes.arn
  subnet_ids      = var.node_subnet_ids
  ami_type        = "BOTTLEROCKET_x86_64"
  instance_types  = ["m7i.large"]
  capacity_type   = "ON_DEMAND"
  scaling_config {
    desired_size = 3
    min_size     = 3
    max_size     = 3
  }
  taint {
    key    = "CriticalAddonsOnly"
    value  = "true"
    effect = "NO_SCHEDULE"
  }
  launch_template {
    id      = aws_launch_template.system.id
    version = aws_launch_template.system.latest_version
  }
  update_config {
    max_unavailable = 1
  }
  depends_on = [aws_iam_role_policy_attachment.nodes, aws_eks_addon.bootstrap]
}
resource "aws_iam_role" "addon" {
  for_each           = local.addon_policies
  name               = "${var.name}-${each.key}"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "pods.eks.amazonaws.com" }, Action = ["sts:AssumeRole", "sts:TagSession"] }] })
}
resource "aws_iam_role_policy_attachment" "addon" {
  for_each   = { for k, v in local.addon_policies : k => v if v.policy != null }
  role       = aws_iam_role.addon[each.key].name
  policy_arn = "arn:aws:iam::aws:policy/${each.value.policy}"
}
resource "aws_iam_role_policy" "ebs_kms" {
  role = aws_iam_role.addon["aws-ebs-csi-driver"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:DescribeKey"], Resource = var.kms_key_arn },
    { Effect = "Allow", Action = ["kms:CreateGrant", "kms:ListGrants", "kms:RevokeGrant"], Resource = var.kms_key_arn, Condition = { Bool = { "kms:GrantIsForAWSResource" = "true" } } }
  ] })
}
resource "aws_eks_addon" "this" {
  for_each                    = setsubtract(local.addon_names, toset(["vpc-cni", "eks-pod-identity-agent"]))
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  addon_version               = lookup(var.addon_versions, each.key, null)
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  configuration_values        = each.key == "vpc-cni" ? jsonencode({ enableNetworkPolicy = "true" }) : (each.key == "coredns" ? jsonencode({ tolerations = [{ key = "CriticalAddonsOnly", operator = "Exists", effect = "NoSchedule" }, { key = "node-role.kubernetes.io/control-plane", operator = "Exists", effect = "NoSchedule" }] }) : null)
  dynamic "pod_identity_association" {
    for_each = contains(keys(local.addon_policies), each.key) ? [local.addon_policies[each.key]] : []
    content {
      role_arn        = aws_iam_role.addon[each.key].arn
      service_account = pod_identity_association.value.service_account
    }
  }
  lifecycle {
    precondition {
      condition     = contains(keys(var.addon_versions), each.key)
      error_message = "Every enabled EKS add-on needs an exact verified version."
    }
  }
  depends_on = [aws_eks_node_group.system, aws_iam_role_policy_attachment.addon, aws_iam_role_policy.ebs_kms, aws_iam_role_policy.mountpoint]
}

# CNI and Pod Identity must exist before compute; nodes have no CNI IAM grants.
resource "aws_eks_addon" "bootstrap" {
  for_each                    = toset(["vpc-cni", "eks-pod-identity-agent"])
  cluster_name                = aws_eks_cluster.this.name
  addon_name                  = each.key
  addon_version               = lookup(var.addon_versions, each.key, null)
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "PRESERVE"
  configuration_values        = each.key == "vpc-cni" ? jsonencode({ enableNetworkPolicy = "true" }) : null
  dynamic "pod_identity_association" {
    for_each = each.key == "vpc-cni" ? ["aws-node"] : []
    content {
      role_arn        = aws_iam_role.addon["vpc-cni"].arn
      service_account = pod_identity_association.value
    }
  }
  lifecycle {
    precondition {
      condition     = contains(keys(var.addon_versions), each.key)
      error_message = "Pin both bootstrap EKS add-on versions before provisioning."
    }
  }
  depends_on = [aws_iam_role_policy_attachment.addon]
}
resource "aws_iam_role_policy" "mountpoint" {
  count = var.enable_mountpoint ? 1 : 0
  role  = aws_iam_role.addon["aws-mountpoint-s3-csi-driver"].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = var.models_bucket_arn },
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${var.models_bucket_arn}/*" },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn }
  ] })
}

# Karpenter selects the node security group by this tag (platform/configuration/nodeclasses.yaml),
# so no account-specific security group ID is written into the manifests.
resource "aws_ec2_tag" "cluster_security_group_karpenter_discovery" {
  resource_id = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
  key         = "karpenter.sh/discovery"
  value       = var.name
}
