data "aws_availability_zones" "available" {
  state = "available"
}
data "aws_ec2_instance_type_offerings" "gpu" {
  for_each      = toset(["g6e.2xlarge", "g6e.4xlarge"])
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [each.value]
  }
}
locals {
  azs         = slice(sort(data.aws_availability_zones.available.names), 0, 3)
  gpu_azs     = setintersection(toset(local.azs), toset(data.aws_ec2_instance_type_offerings.gpu["g6e.2xlarge"].locations), toset(data.aws_ec2_instance_type_offerings.gpu["g6e.4xlarge"].locations))
  app_cidrs   = ["10.40.0.0/19", "10.40.32.0/19", "10.40.64.0/19"]
  data_cidrs  = ["10.40.96.0/24", "10.40.97.0/24", "10.40.98.0/24"]
  plane_cidrs = ["10.40.100.0/28", "10.40.100.16/28", "10.40.100.32/28"]
  nat_cidrs   = ["10.40.104.0/24", "10.40.105.0/24", "10.40.106.0/24"]
  endpoints   = toset(["ecr.api", "ecr.dkr", "sts", "secretsmanager", "kms", "logs", "ec2", "elasticloadbalancing", "ssm", "ssmmessages", "eks-auth", "monitoring", "autoscaling", "sqs", "aps-workspaces", "aps"])
}
resource "aws_vpc" "this" {
  cidr_block           = "10.40.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = var.name }
  lifecycle {
    precondition {
      condition     = length(local.gpu_azs) > 0
      error_message = "No selected AZ offers both g6e sizes. Review region before planning."
    }
  }
}
resource "aws_subnet" "app" {
  count                   = 3
  vpc_id                  = aws_vpc.this.id
  availability_zone       = local.azs[count.index]
  cidr_block              = local.app_cidrs[count.index]
  map_public_ip_on_launch = false
  tags = {
    Name                              = "${var.name}-app-${count.index}"
    "kubernetes.io/role/internal-elb" = "1"
    "karpenter.sh/discovery"          = var.name
    "rag.bdc/gpu-available"           = contains(local.gpu_azs, local.azs[count.index]) ? "true" : "false"
  }
}
resource "aws_subnet" "data" {
  count                   = 3
  vpc_id                  = aws_vpc.this.id
  availability_zone       = local.azs[count.index]
  cidr_block              = local.data_cidrs[count.index]
  map_public_ip_on_launch = false
}
resource "aws_subnet" "plane" {
  count                   = 3
  vpc_id                  = aws_vpc.this.id
  availability_zone       = local.azs[count.index]
  cidr_block              = local.plane_cidrs[count.index]
  map_public_ip_on_launch = false
}
# The public subnets contain only NAT gateways; no public workloads or LBs.
resource "aws_subnet" "nat" {
  count                   = 3
  vpc_id                  = aws_vpc.this.id
  availability_zone       = local.azs[count.index]
  cidr_block              = local.nat_cidrs[count.index]
  map_public_ip_on_launch = false
}
resource "aws_internet_gateway" "nat" {
  vpc_id = aws_vpc.this.id
}
resource "aws_eip" "nat" {
  #checkov:skip=CKV2_AWS_19:These EIPs are attached to aws_nat_gateway.this via allocation_id, not EC2 instances.
  count  = 3
  domain = "vpc"
}
resource "aws_nat_gateway" "this" {
  count         = 3
  allocation_id = aws_eip.nat[count.index].id
  subnet_id     = aws_subnet.nat[count.index].id
  depends_on    = [aws_internet_gateway.nat]
}
resource "aws_route_table" "app" {
  count  = 3
  vpc_id = aws_vpc.this.id
  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.this[count.index].id
  }
}
resource "aws_route_table" "isolated" {
  vpc_id = aws_vpc.this.id
}
resource "aws_route_table" "nat" {
  vpc_id = aws_vpc.this.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.nat.id
  }
}
resource "aws_route_table_association" "app" {
  count          = 3
  subnet_id      = aws_subnet.app[count.index].id
  route_table_id = aws_route_table.app[count.index].id
}
resource "aws_route_table_association" "data" {
  count          = 3
  subnet_id      = aws_subnet.data[count.index].id
  route_table_id = aws_route_table.isolated.id
}
resource "aws_route_table_association" "plane" {
  count          = 3
  subnet_id      = aws_subnet.plane[count.index].id
  route_table_id = aws_route_table.isolated.id
}
resource "aws_route_table_association" "nat" {
  count          = 3
  subnet_id      = aws_subnet.nat[count.index].id
  route_table_id = aws_route_table.nat.id
}
data "aws_region" "this" {}
resource "aws_security_group" "endpoints" {
  name        = "${var.name}-endpoints"
  description = "Private AWS APIs from VPC only."
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "TLS from nodes and pods"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [aws_vpc.this.cidr_block]
  }
}
resource "aws_security_group" "nlb" {
  #checkov:skip=CKV2_AWS_5:Argo-managed AWS Load Balancer Controller attaches this SG using the Service annotation and nlb_security_group_id output; no Terraform LB is created.
  name        = "${var.name}-internal-nlb"
  description = "Only the university proxy may reach API TLS."
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "University proxy"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = [var.connection_cidr]
  }
  egress {
    description = "API and NLB health checks"
    from_port   = 8443
    to_port     = 8443
    protocol    = "tcp"
    cidr_blocks = local.app_cidrs
  }
}
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.this.id
  service_name      = "com.amazonaws.${data.aws_region.this.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = aws_route_table.app[*].id
}
resource "aws_vpc_endpoint" "private" {
  for_each            = local.endpoints
  vpc_id              = aws_vpc.this.id
  service_name        = "com.amazonaws.${data.aws_region.this.region}.${each.key}"
  vpc_endpoint_type   = "Interface"
  private_dns_enabled = true
  subnet_ids          = aws_subnet.app[*].id
  security_group_ids  = [aws_security_group.endpoints.id]
}
resource "aws_kms_key" "logs" {
  description             = "VPC flow log encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.this.account_id}:root" }, Action = "kms:*", Resource = "*" },
    { Effect = "Allow", Principal = { Service = "logs.${data.aws_region.this.region}.amazonaws.com" }, Action = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"], Resource = "*", Condition = { ArnLike = { "kms:EncryptionContext:aws:logs:arn" = "arn:aws:logs:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:log-group:/aws/vpc/${var.name}" } } }
  ] })
}
data "aws_caller_identity" "this" {}
resource "aws_cloudwatch_log_group" "flow" {
  name              = "/aws/vpc/${var.name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = aws_kms_key.logs.arn
}
resource "aws_iam_role" "flow" {
  name               = "${var.name}-flow-logs"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "vpc-flow-logs.amazonaws.com" }, Action = "sts:AssumeRole" }] })
}
resource "aws_iam_role_policy" "flow" {
  role   = aws_iam_role.flow.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogGroups", "logs:DescribeLogStreams"], Resource = "${aws_cloudwatch_log_group.flow.arn}:*" }] })
}
resource "aws_flow_log" "this" {
  vpc_id          = aws_vpc.this.id
  traffic_type    = "ALL"
  iam_role_arn    = aws_iam_role.flow.arn
  log_destination = aws_cloudwatch_log_group.flow.arn
}

data "aws_prefix_list" "s3" {
  prefix_list_id = aws_vpc_endpoint.s3.prefix_list_id
}

resource "aws_default_security_group" "deny_all" {
  vpc_id  = aws_vpc.this.id
  ingress = []
  egress  = []
  tags    = { Name = "${var.name}-default-deny-all" }
}
