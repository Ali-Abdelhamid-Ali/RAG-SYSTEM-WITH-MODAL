locals {
  name = "rag-${var.environment}"
}
module "network" {
  log_retention_days = var.log_retention_days
  source             = "../modules/network"
  name               = local.name
  connection_cidr    = var.connection_cidr
}
module "storage" {
  enable_cross_region_replication = var.enable_cross_region_replication
  replication_destination         = var.replication_destination
  source                          = "../modules/storage"
  name                            = local.name
  vpc_id                          = module.network.vpc_id
  subnet_ids                      = module.network.app_subnets
}
module "eks" {
  kubernetes_version          = var.kubernetes_version
  kubernetes_support_end_time = var.kubernetes_support_end_time
  log_retention_days          = var.log_retention_days
  source                      = "../modules/eks"
  name                        = local.name
  subnet_ids                  = module.network.plane_subnets
  node_subnet_ids             = module.network.app_subnets
  kms_key_arn                 = module.storage.kms_key_arn
  admin_role_arn              = var.admin_role_arn
  addon_versions              = var.addon_versions
  enable_mountpoint           = var.enable_mountpoint
  models_bucket_arn           = module.storage.buckets["models"].arn
}
module "karpenter" {
  source       = "../modules/karpenter"
  name         = local.name
  cluster_name = module.eks.cluster_name
  cluster_arn  = module.eks.cluster_arn
  kms_key_arn  = module.storage.kms_key_arn
}
module "data" {
  log_retention_days     = var.log_retention_days
  source                 = "../modules/data"
  name                   = local.name
  vpc_id                 = module.network.vpc_id
  subnet_ids             = module.network.data_subnets
  kms_key_arn            = module.storage.kms_key_arn
  valkey_auth_secret_arn = var.valkey_auth_secret_arn
  alerts_topic_arn       = module.observability.alerts_topic_arn
}
module "observability" {
  enable_eks_runtime_monitoring = var.enable_eks_runtime_monitoring
  log_retention_days            = var.log_retention_days
  source                        = "../modules/observability"
  name                          = local.name
}
module "identity" {
  vpc_id                    = module.network.vpc_id
  cluster_security_group_id = module.eks.cluster_security_group_id
  nlb_security_group_id     = module.network.nlb_security_group_id
  source                    = "../modules/identity"
  name                      = local.name
  cluster_name              = module.eks.cluster_name
  kms_key_arn               = module.storage.kms_key_arn
  buckets                   = module.storage.buckets
  amp_arn                   = module.observability.amp_arn
  github_repository         = var.github_repository
  ecr_arns                  = module.storage.ecr_arns
}
module "connectivity" {
  log_retention_days      = var.log_retention_days
  source                  = "../modules/connectivity"
  name                    = local.name
  vpc_id                  = module.network.vpc_id
  subnet_id               = module.network.app_subnets[0]
  route_table_ids         = module.network.app_route_tables
  kms_key_arn             = module.storage.kms_key_arn
  mode                    = var.connectivity_mode
  router_ami_id           = var.router_ami_id
  tailscale_secret_arn    = var.tailscale_secret_arn
  vpn_customer_gateway_ip = var.vpn_customer_gateway_ip
}
resource "aws_route53_record" "mariadb" {
  zone_id = module.connectivity.private_zone_id
  name    = "mariadb.rag.internal"
  type    = "CNAME"
  ttl     = 60
  records = [module.data.mariadb_endpoint]
}
resource "aws_route53_record" "redis" {
  zone_id = module.connectivity.private_zone_id
  name    = "redis.rag.internal"
  type    = "CNAME"
  ttl     = 60
  records = [module.data.valkey_endpoint]
}
