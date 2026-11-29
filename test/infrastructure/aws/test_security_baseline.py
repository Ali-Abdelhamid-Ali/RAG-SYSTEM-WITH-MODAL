"""Offline regression guards for the resource-specific AWS security baseline."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TF = ROOT / "infrastructure/aws/terraform"


def resource(text, kind, name):
    match = re.search(rf'^resource "{re.escape(kind)}" "{re.escape(name)}" {{\n(.*?)^}}', text, re.M | re.S)
    assert match is not None, f"missing {kind}.{name}"
    return match.group(1)


def test_each_bucket_has_connected_encryption_retention_notifications_and_public_block():
    text = (TF / "modules/storage/main.tf").read_text()
    for name in ["models", "backups", "artifacts", "access_logs"]:
        assert 'force_destroy = false' in resource(text, "aws_s3_bucket", name)
        for kind in ["aws_s3_bucket_versioning", "aws_s3_bucket_server_side_encryption_configuration",
                     "aws_s3_bucket_lifecycle_configuration", "aws_s3_bucket_public_access_block",
                     "aws_s3_bucket_notification"]:
            body = resource(text, kind, name)
            assert re.search(rf'bucket\s*=\s*aws_s3_bucket\.{name}\.id', body)
        encryption = resource(text, "aws_s3_bucket_server_side_encryption_configuration", name)
        assert '"aws:kms"' in encryption and 'aws_kms_key.this.arn' in encryption
        assert '"Enabled"' in resource(text, "aws_s3_bucket_versioning", name)
        public = resource(text, "aws_s3_bucket_public_access_block", name)
        for flag in ["block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"]:
            assert re.search(rf'{flag}\s*=\s*true', public)
        assert re.search(r'eventbridge\s*=\s*true', resource(text, "aws_s3_bucket_notification", name))
        lifecycle = resource(text, "aws_s3_bucket_lifecycle_configuration", name)
        assert "abort_incomplete_multipart_upload" in lifecycle
        assert "var.s3_noncurrent_retention_days" in lifecycle
        if name != "access_logs":
            logs = resource(text, "aws_s3_bucket_logging", name)
            assert re.search(r'target_bucket\s*=\s*aws_s3_bucket.access_logs.id', logs)
            assert 'checkov:skip=CKV_AWS_18:' not in resource(text, "aws_s3_bucket", name)
    key = resource(text, "aws_kms_key", "this")
    assert re.search(r"policy\s*=\s*jsonencode\(", key)
    assert "logging.s3.amazonaws.com" in key


def test_log_retention_is_a_year_or_more_in_every_module_and_is_wired_from_stack():
    stack = (TF / "stack/main.tf").read_text()
    for module in ["eks", "network", "observability", "data", "connectivity"]:
        main = (TF / f"modules/{module}/main.tf").read_text()
        groups = re.findall(r'^resource "aws_cloudwatch_log_group" "[^"]+" {\n(.*?)^}', main, re.M | re.S)
        assert groups
        for group in groups:
            assert re.search(r'retention_in_days\s*=\s*var.log_retention_days', group)
            assert "kms_key_id" in group
        variables = (TF / f"modules/{module}/variables.tf").read_text()
        retention = re.search(r'^variable "log_retention_days" {\n(.*?)^}', variables, re.M | re.S).group(1)
        assert re.search(r'default\s*=\s*365', retention)
        allowed = re.search(r'contains\(\[([^]]+)\], var.log_retention_days\)', retention).group(1)
        assert min(int(v) for v in allowed.split(',')) >= 365
        module_block = re.search(rf'^module "{module}" {{\n(.*?)^}}', stack, re.M | re.S).group(1)
        assert re.search(r'log_retention_days\s*=\s*var.log_retention_days', module_block)


def test_enhanced_monitoring_cfn_notifications_and_private_resolver_logs():
    data = (TF / "modules/data/main.tf").read_text()
    db = resource(data, "aws_db_instance", "this")
    assert re.search(r'monitoring_interval\s*=\s*60', db)
    assert re.search(r'monitoring_role_arn\s*=\s*aws_iam_role.enhanced_monitoring.arn', db)
    role = resource(data, "aws_iam_role", "enhanced_monitoring")
    assert "monitoring.rds.amazonaws.com" in role and "aws:SourceArn" in role and "aws:SourceAccount" in role
    assert "AmazonRDSEnhancedMonitoringRole" in data
    assert "var.alerts_topic_arn" in resource(data, "aws_cloudformation_stack", "valkey")
    connectivity = (TF / "modules/connectivity/main.tf").read_text()
    assert "aws_cloudwatch_log_group.resolver.arn" in resource(connectivity, "aws_route53_resolver_query_log_config", "private")
    assert re.search(r'resource_id\s*=\s*var.vpc_id', resource(connectivity, "aws_route53_resolver_query_log_config_association", "private"))


def test_iam_writes_are_scoped_and_default_sg_denies_all():
    text = (TF / "modules/identity/main.tf").read_text()
    lbc = resource(text, "aws_iam_role_policy", "lbc")
    assert '"ec2:Describe*"' not in lbc and '"elasticloadbalancing:Describe*"' not in lbc
    statements = re.findall(r'{\n\s+Sid\s*=\s*"([^"]+)"(.*?)\n\s+}', lbc, re.S)
    assert len(statements) >= 10
    for name, statement in statements:
        if re.search(r'Resource\s*=\s*"\*"', statement):
            assert name == "RegionalDiscovery"
        else:
            assert "Condition" in statement
    assert '"elasticloadbalancing:Scheme" = "internal"' in lbc
    assert "var.cluster_security_group_id" in lbc and "var.nlb_security_group_id" in lbc
    assert ":listener/net/${var.cluster_name}-api/*/*" in lbc
    assert ":loadbalancer/net/${var.cluster_name}-api/*" in lbc
    assert "aws:RequestTag/elbv2.k8s.aws/cluster" in lbc and "aws:ResourceTag/elbv2.k8s.aws/cluster" in lbc
    network = (TF / "modules/network/main.tf").read_text()
    sg = resource(network, "aws_default_security_group", "deny_all")
    assert re.search(r'ingress\s*=\s*\[\]', sg) and re.search(r'egress\s*=\s*\[\]', sg)


def test_cost_and_support_switches_fail_closed():
    variables = (TF / "stack/variables.tf").read_text()
    flag = re.search(r'^variable "enable_cross_region_replication" {\n(.*?)^}', variables, re.M | re.S).group(1)
    assert re.search(r'default\s*=\s*false', flag)
    replica = (TF / "modules/storage/replication.tf").read_text()
    assert "var.enable_cross_region_replication ? local.buckets : {}" in replica
    assert "local.replica.region != data.aws_region.this.region" in replica
    assert "var.replication_destination != null" in replica
    eks = (TF / "modules/eks/main.tf").read_text()
    cluster = resource(eks, "aws_eks_cluster", "this")
    assert 'support_type = "EXTENDED"' in cluster
    assert "var.kubernetes_support_end_time == null ? false" in cluster
    assert "timecmp(plantimestamp(), var.kubernetes_support_end_time) < 0" in cluster
    observability = (TF / "modules/observability/main.tf").read_text()
    for feature in ["S3_DATA_EVENTS", "EKS_AUDIT_LOGS", "EBS_MALWARE_PROTECTION"]:
        assert f'"{feature}"' in observability
    assert 'name        = "RUNTIME_MONITORING"' in observability
    assert 'var.enable_eks_runtime_monitoring ? "ENABLED" : "DISABLED"' in observability


def test_waivers_are_local_documented_and_never_disable_a_whole_check_globally():
    expected = {"CKV_AWS_18", "CKV_AWS_144", "CKV_AWS_339", "CKV2_AWS_3", "CKV2_AWS_5",
                "CKV2_AWS_19", "CKV2_AWS_38", "CKV2_AWS_39", "CKV2_AWS_57"}
    found = set()
    for path in TF.rglob("*.tf"):
        text = path.read_text()
        for match in re.finditer(r'#checkov:skip=(CKV2?_AWS_\d+):([^\n]+)', text):
            assert len(match.group(2).strip()) >= 40
            # An exception must occur inside an individual resource body.
            prefix = text[:match.start()]
            assert prefix.rfind('resource "') > prefix.rfind('\n}')
            found.add(match.group(1))
    assert found == expected
    script = (ROOT / "infrastructure/aws/tools/validate.sh").read_text()
    assert "--skip-check" not in script
    readme = (ROOT / "infrastructure/aws/README.md").read_text()
    assert "## Security baseline" in readme
    for check in expected:
        assert check in readme
