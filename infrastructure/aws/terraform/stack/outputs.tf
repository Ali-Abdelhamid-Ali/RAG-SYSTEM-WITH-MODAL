output "cluster_name" {
  description = "Private cluster."
  value       = module.eks.cluster_name
}

output "private_endpoint" {
  description = "Use from an authorized VPC/tailnet runner."
  value       = module.eks.endpoint
}

output "gpu_azs" {
  description = "AZs verified by EC2 offerings."
  value       = module.network.gpu_azs
}

output "models_bucket" {
  description = "Set the immutable model release prefix in manifests."
  value       = module.storage.buckets["models"].name
}

output "efs_id" {
  description = "Replace platform EFS placeholder."
  value       = module.storage.efs_id
}

output "efs_access_point_id" {
  description = "Fixed POSIX access point."
  value       = module.storage.efs_access_point_id
}

output "kms_key_arn" {
  description = "Replace NodeClass and StorageClass KMS placeholders."
  value       = module.storage.kms_key_arn
}

output "instance_profile_name" {
  description = "NodeClass instance profile."
  value       = module.karpenter.instance_profile_name
}

output "interruption_queue" {
  description = "Karpenter values."
  value       = module.karpenter.queue_name
}

output "nlb_security_group_id" {
  description = "Set NLB annotation; no public ingress."
  value       = module.network.nlb_security_group_id
}

output "cluster_security_group_id" {
  description = "Set NodeClass security group selector."
  value       = module.eks.cluster_security_group_id
}

output "mariadb_endpoint" {
  description = "Use actual RDS hostname in TLS DSNs."
  value       = module.data.mariadb_endpoint
}

output "valkey_endpoint" {
  description = "Use actual Valkey hostname in rediss DSNs."
  value       = module.data.valkey_endpoint
}

output "ecr_urls" {
  description = "Supply reviewed digest images."
  value       = module.storage.ecr_urls
}

output "pod_role_arns" {
  description = "Pod Identity bindings."
  value       = module.identity.role_arns
}

output "amp_endpoint" {
  description = "Optional monitoring remote write."
  value       = module.observability.amp_endpoint
}

output "s3_gateway_cidrs" {
  description = "Regional S3 IP ranges required by serving weights egress."
  value       = module.network.s3_gateway_cidrs
}
