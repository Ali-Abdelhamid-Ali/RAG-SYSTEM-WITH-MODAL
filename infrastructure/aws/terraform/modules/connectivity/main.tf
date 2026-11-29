locals {
  tailscale = var.mode == "tailscale"
}
resource "aws_route53_zone" "private" {
  #checkov:skip=CKV2_AWS_38:DNSSEC signing applies only to public hosted zones; this zone has a VPC association and is private.
  #checkov:skip=CKV2_AWS_39:Hosted-zone query logging is public-only; private VPC DNS queries are logged by aws_route53_resolver_query_log_config.private below.
  name = "rag.internal"
  vpc {
    vpc_id = var.vpc_id
  }
}
resource "aws_security_group" "router" {
  count       = local.tailscale ? 1 : 0
  name        = "${var.name}-router"
  description = "Private subnet router; no SSH."
  vpc_id      = var.vpc_id
  ingress {
    description = "Application to university HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["10.40.0.0/16"]
  }
  egress {
    description = "SSM, Tailscale control and DERP via NAT; university TLS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  egress {
    description = "Tailnet direct UDP and STUN via NAT"
    from_port   = 0
    to_port     = 65535
    protocol    = "udp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    description = "University proxy return traffic to private API"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["100.114.37.110/32"]
  }
}
resource "aws_network_interface" "router" {
  count             = local.tailscale ? 1 : 0
  subnet_id         = var.subnet_id
  security_groups   = [aws_security_group.router[0].id]
  source_dest_check = false
  tags              = { Name = "${var.name}-router-data" }
}
resource "aws_iam_role" "router" {
  count              = local.tailscale ? 1 : 0
  name               = "${var.name}-router"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }] })
}
resource "aws_iam_role_policy_attachment" "ssm" {
  count      = local.tailscale ? 1 : 0
  role       = aws_iam_role.router[0].name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}
resource "aws_iam_role_policy" "router" {
  count = local.tailscale ? 1 : 0
  role  = aws_iam_role.router[0].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = var.tailscale_secret_arn },
    { Effect = "Allow", Action = ["kms:Decrypt"], Resource = var.kms_key_arn },
    { Effect = "Allow", Action = ["ec2:AttachNetworkInterface", "ec2:ModifyInstanceAttribute"], Resource = [aws_network_interface.router[0].arn, "arn:aws:ec2:*:*:instance/*"] },
    { Effect = "Allow", Action = ["ec2:DescribeNetworkInterfaces"], Resource = "*" }
  ] })
}
resource "aws_iam_instance_profile" "router" {
  count = local.tailscale ? 1 : 0
  name  = "${var.name}-router"
  role  = aws_iam_role.router[0].name
}
data "aws_region" "this" {}
resource "aws_launch_template" "router" {
  count         = local.tailscale ? 1 : 0
  name_prefix   = "${var.name}-router-"
  image_id      = var.router_ami_id
  instance_type = "t3.small"
  iam_instance_profile {
    name = aws_iam_instance_profile.router[0].name
  }
  network_interfaces {
    device_index                = 0
    associate_public_ip_address = false
    security_groups             = [aws_security_group.router[0].id]
    delete_on_termination       = true
  }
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
      volume_size           = 20
      delete_on_termination = true
    }
  }
  user_data = base64encode(templatefile("${path.module}/router.sh.tftpl", {
    region = data.aws_region.this.region
    eni    = aws_network_interface.router[0].id
    secret = var.tailscale_secret_arn
    name   = var.name
  }))
  lifecycle {
    precondition {
      condition     = var.router_ami_id != null && var.tailscale_secret_arn != null
      error_message = "Tailscale needs a reviewed prebuilt AMI and existing auth secret ARN."
    }
  }
}
resource "aws_autoscaling_group" "router" {
  count               = local.tailscale ? 1 : 0
  name                = "${var.name}-router"
  min_size            = 1
  max_size            = 1
  desired_capacity    = 1
  vpc_zone_identifier = [var.subnet_id]
  launch_template {
    id      = aws_launch_template.router[0].id
    version = aws_launch_template.router[0].latest_version
  }
  tag {
    key                 = "Name"
    value               = "${var.name}-router"
    propagate_at_launch = true
  }
}
resource "aws_route" "tailscale" {
  count                  = local.tailscale ? length(var.route_table_ids) : 0
  route_table_id         = var.route_table_ids[count.index]
  destination_cidr_block = "100.114.37.110/32"
  network_interface_id   = aws_network_interface.router[0].id
}
resource "aws_customer_gateway" "university" {
  count      = local.tailscale ? 0 : 1
  bgp_asn    = var.vpn_bgp_asn
  ip_address = var.vpn_customer_gateway_ip
  type       = "ipsec.1"
  lifecycle {
    precondition {
      condition     = var.vpn_customer_gateway_ip != null
      error_message = "VPN mode requires a reviewed university public gateway IP."
    }
  }
}
resource "aws_vpn_gateway" "this" {
  count  = local.tailscale ? 0 : 1
  vpc_id = var.vpc_id
}
resource "aws_vpn_connection" "university" {
  count               = local.tailscale ? 0 : 1
  vpn_gateway_id      = aws_vpn_gateway.this[0].id
  customer_gateway_id = aws_customer_gateway.university[0].id
  type                = "ipsec.1"
  static_routes_only  = true
}
resource "aws_vpn_connection_route" "university" {
  count                  = local.tailscale ? 0 : 1
  destination_cidr_block = "100.114.37.110/32"
  vpn_connection_id      = aws_vpn_connection.university[0].id
}
resource "aws_route" "vpn" {
  count                  = local.tailscale ? 0 : length(var.route_table_ids)
  route_table_id         = var.route_table_ids[count.index]
  destination_cidr_block = "100.114.37.110/32"
  gateway_id             = aws_vpn_gateway.this[0].id
}

data "aws_caller_identity" "this" {}
resource "aws_cloudwatch_log_group" "resolver" {
  name              = "/aws/route53resolver/${var.name}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}
resource "aws_cloudwatch_log_resource_policy" "resolver" {
  policy_name     = "${var.name}-resolver-query-logs"
  policy_document = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "route53resolver.amazonaws.com" }, Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.resolver.arn}:*", Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id }, ArnLike = { "aws:SourceArn" = "arn:aws:route53resolver:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:resolver-query-log-config/*" } } }] })
}
resource "aws_route53_resolver_query_log_config" "private" {
  name            = "${var.name}-private-dns"
  destination_arn = aws_cloudwatch_log_group.resolver.arn
  depends_on      = [aws_cloudwatch_log_resource_policy.resolver]
}
resource "aws_route53_resolver_query_log_config_association" "private" {
  resolver_query_log_config_id = aws_route53_resolver_query_log_config.private.id
  resource_id                  = var.vpc_id
}
