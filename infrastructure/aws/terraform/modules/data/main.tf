resource "aws_security_group" "data" {
  name        = "${var.name}-data"
  description = "Database TLS only from private application subnets."
  vpc_id      = var.vpc_id
  dynamic "ingress" {
    for_each = toset([3306, 6379])
    content {
      description = "Private database access"
      from_port   = ingress.value
      to_port     = ingress.value
      protocol    = "tcp"
      cidr_blocks = ["10.40.0.0/19", "10.40.32.0/19", "10.40.64.0/19"]
    }
  }
}
resource "aws_db_subnet_group" "this" {
  name       = var.name
  subnet_ids = var.subnet_ids
}
resource "aws_db_parameter_group" "this" {
  name   = "${var.name}-mariadb1011"
  family = "mariadb10.11"
  parameter {
    name  = "require_secure_transport"
    value = "ON"
  }
}
resource "aws_db_instance" "this" {
  monitoring_interval                   = 60
  monitoring_role_arn                   = aws_iam_role.enhanced_monitoring.arn
  depends_on                            = [aws_iam_role_policy_attachment.enhanced_monitoring, aws_cloudwatch_log_group.rds_os_metrics, aws_cloudwatch_log_group.rds_exports]
  identifier                            = var.name
  engine                                = "mariadb"
  engine_version                        = "10.11"
  instance_class                        = "db.m7g.large"
  allocated_storage                     = 100
  max_allocated_storage                 = 1000
  storage_type                          = "gp3"
  storage_encrypted                     = true
  kms_key_id                            = var.kms_key_arn
  multi_az                              = true
  publicly_accessible                   = false
  db_name                               = "rag"
  username                              = "rag_admin"
  manage_master_user_password           = true
  master_user_secret_kms_key_id         = var.kms_key_arn
  db_subnet_group_name                  = aws_db_subnet_group.this.name
  vpc_security_group_ids                = [aws_security_group.data.id]
  parameter_group_name                  = aws_db_parameter_group.this.name
  backup_retention_period               = 14
  deletion_protection                   = true
  skip_final_snapshot                   = false
  final_snapshot_identifier             = "${var.name}-final"
  performance_insights_enabled          = true
  performance_insights_kms_key_id       = var.kms_key_arn
  performance_insights_retention_period = 7
  enabled_cloudwatch_logs_exports       = ["error", "slowquery"]
  auto_minor_version_upgrade            = true
  copy_tags_to_snapshot                 = true
}
resource "aws_elasticache_subnet_group" "this" {
  name       = var.name
  subnet_ids = var.subnet_ids
}
resource "aws_elasticache_parameter_group" "this" {
  name   = "${var.name}-valkey"
  family = "valkey8"
  parameter {
    name  = "maxmemory-policy"
    value = "noeviction"
  }
}
# CloudFormation resolves the secret server-side; Terraform never reads its value.
# This avoids plaintext AUTH in Terraform state (ElastiCache's direct API needs it).
resource "aws_cloudformation_stack" "valkey" {
  notification_arns = [var.alerts_topic_arn]
  name              = "${var.name}-valkey"
  template_body = jsonencode({
    AWSTemplateFormatVersion = "2010-09-09"
    Resources = { ChatCache = { Type = "AWS::ElastiCache::ReplicationGroup", Properties = {
      ReplicationGroupDescription = "Private chat Valkey; auth-replay stays on EBS"
      ReplicationGroupId          = var.name
      Engine                      = "valkey"
      EngineVersion               = "8.0"
      CacheNodeType               = "cache.r7g.large"
      NumCacheClusters            = 2
      AutomaticFailoverEnabled    = true
      MultiAZEnabled              = true
      AtRestEncryptionEnabled     = true
      TransitEncryptionEnabled    = true
      TransitEncryptionMode       = "required"
      KmsKeyId                    = var.kms_key_arn
      AuthToken                   = "{{resolve:secretsmanager:${var.valkey_auth_secret_arn}:SecretString:auth_token}}"
      CacheSubnetGroupName        = aws_elasticache_subnet_group.this.name
      CacheParameterGroupName     = aws_elasticache_parameter_group.this.name
      SecurityGroupIds            = [aws_security_group.data.id]
      SnapshotRetentionLimit      = 14
    }, DeletionPolicy = "Snapshot", UpdateReplacePolicy = "Snapshot" } }
    Outputs = { PrimaryEndpoint = { Value = { "Fn::GetAtt" = ["ChatCache", "PrimaryEndPoint.Address"] } } }
  })
}

resource "aws_iam_role" "enhanced_monitoring" {
  name               = "${var.name}-rds-monitoring"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "monitoring.rds.amazonaws.com" }, Action = "sts:AssumeRole", Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.this.account_id }, ArnLike = { "aws:SourceArn" = "arn:aws:rds:${data.aws_region.this.region}:${data.aws_caller_identity.this.account_id}:db:${var.name}" } } }] })
}
data "aws_caller_identity" "this" {}
data "aws_region" "this" {}
resource "aws_iam_role_policy_attachment" "enhanced_monitoring" {
  role       = aws_iam_role.enhanced_monitoring.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonRDSEnhancedMonitoringRole"
}
resource "aws_cloudwatch_log_group" "rds_os_metrics" {
  name              = "RDSOSMetrics"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}
resource "aws_cloudwatch_log_group" "rds_exports" {
  for_each          = toset(["error", "slowquery"])
  name              = "/aws/rds/instance/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.kms_key_arn
}
