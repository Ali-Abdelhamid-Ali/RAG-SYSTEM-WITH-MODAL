output "vpc_id" {
  description = "Private VPC."
  value       = aws_vpc.this.id
}

output "app_subnets" {
  description = "Node and pod subnets."
  value       = aws_subnet.app[*].id
}

output "data_subnets" {
  description = "Isolated data subnets."
  value       = aws_subnet.data[*].id
}

output "plane_subnets" {
  description = "EKS control plane subnets."
  value       = aws_subnet.plane[*].id
}

output "app_route_tables" {
  description = "Tailscale route targets."
  value       = aws_route_table.app[*].id
}

output "gpu_azs" {
  description = "AZs offering both g6e sizes."
  value       = sort(tolist(local.gpu_azs))
}

output "nlb_security_group_id" {
  description = "NLB university-only ingress group."
  value       = aws_security_group.nlb.id
}

output "s3_gateway_cidrs" {
  description = "Review and add these regional S3 gateway ranges to the weights HTTPS NetworkPolicy."
  value       = data.aws_prefix_list.s3.cidr_blocks
}
