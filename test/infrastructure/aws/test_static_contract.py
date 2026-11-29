"""AWS invariants without credentials, provider downloads, or cloud calls."""
import re
import shutil
import subprocess
from ipaddress import ip_network
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
TF = ROOT / "infrastructure/aws/terraform"


@pytest.fixture(scope="module")
def rendered():
    if not shutil.which("kubectl"):
        pytest.skip("kubectl unavailable: offline AWS overlay render requires kubectl kustomize")
    output = subprocess.run(["kubectl", "kustomize", str(ROOT / "infrastructure/k8s/overlays/aws-prod")],
                            capture_output=True, text=True, check=True).stdout
    return output, [d for d in yaml.safe_load_all(output) if d]


def one(documents, kind, name):
    return next(d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name)


def test_render_has_no_modal_destinations_or_proxy(rendered):
    text, documents = rendered
    assert not re.search(r"https?://[^\s'\"]*modal\.(?:run|com)", text, re.I)
    assert "192.0.2." not in text
    for d in documents:
        if d["kind"] == "ConfigMap":
            assert "HTTPS_PROXY" not in d.get("data", {})
            assert "GPU_SCALE_URL" not in d.get("data", {})
            assert d.get("data", {}).get("RAVEN_GPU_SCALE_ENABLED", "false") == "false"
    assert one(documents, "ConfigMap", "gateway-config")["data"]["MEDMO_SERVER_URL"] == "https://medmo-epp:8443"


def test_private_tls_passthrough_and_managed_data_preserve_replay(rendered):
    _, docs = rendered
    api = one(docs, "Service", "api")
    assert api["spec"]["type"] == "LoadBalancer"
    assert api["metadata"]["annotations"]["service.beta.kubernetes.io/aws-load-balancer-name"] == "rag-prod-api"
    assert api["metadata"]["annotations"]["service.beta.kubernetes.io/aws-load-balancer-scheme"] == "internal"
    assert api["spec"]["ports"] == [{"name": "https", "port": 443, "protocol": "TCP", "targetPort": "https"}]
    assert api["spec"]["loadBalancerSourceRanges"] == ["100.114.37.110/32"]
    assert not any(d["kind"] == "Ingress" for d in docs)
    for name in ["redis", "mariadb-rag"]:
        assert one(docs, "Service", name)["spec"]["type"] == "ExternalName"
        assert not any(d["kind"] in ["StatefulSet", "PodDisruptionBudget", "ServiceAccount"] and d["metadata"]["name"] == name for d in docs)
    for name in ["qdrant", "auth-replay"]:
        assert one(docs, "StatefulSet", name)
    replay = one(docs, "StatefulSet", "auth-replay")
    assert "everysec" in str(replay)


def test_gpu_mounts_identity_and_manual_preparation(rendered):
    _, docs = rendered
    pod = one(docs, "Deployment", "medmo")["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"karpenter.k8s.aws/instance-gpu-name": "l40s"}
    assert any(t["key"] == "nvidia.com/gpu" for t in pod["tolerations"])
    assert pod["containers"][0]["resources"]["requests"]["cpu"] == "6"
    assert pod["containers"][0]["resources"]["requests"]["memory"] == "48Gi"
    assert next(v for v in pod["volumes"] if v["name"] == "weights").get("emptyDir")
    assert [c["name"] for c in pod["initContainers"]] == ["fetch-weights", "verify-weights"]
    assert not any(d["kind"] == "PersistentVolumeClaim" and d["metadata"]["name"] == "rag-model-weights" for d in docs)
    job = one(docs, "Job", "prepare-weights")
    assert job["spec"]["suspend"] is True
    assert job["spec"]["template"]["spec"]["serviceAccountName"] == "prepare-weights"
    assert "--verify-only" in str(job) and "s3 sync" in str(job)


def test_no_latest_or_public_loadbalancers(rendered):
    _, docs = rendered
    for d in docs:
        if d["kind"] == "Service" and d["spec"].get("type") == "LoadBalancer":
            assert d["metadata"]["annotations"]["service.beta.kubernetes.io/aws-load-balancer-scheme"] == "internal"
        pod = d.get("spec", {}).get("template", {}).get("spec", {})
        if d["kind"] == "CronJob":
            pod = d["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        for c in pod.get("containers", []) + pod.get("initContainers", []):
            assert ":latest" not in c["image"]
            assert ".dkr.ecr." in c["image"] and "@sha256:" in c["image"]


def test_terraform_private_encrypted_imdsv2_and_scoped_secrets():
    texts = {str(p.relative_to(TF)): p.read_text() for p in TF.rglob("*.tf")}
    combined = "\n".join(texts.values())
    eks = texts["modules/eks/main.tf"]
    assert re.search(r"endpoint_public_access\s*=\s*false", eks)
    assert re.search(r'authentication_mode\s*=\s*"API"', eks)
    assert re.search(r'version\s*=\s*var.kubernetes_version', eks)
    assert re.search(r'default\s*=\s*"1.33"', texts['modules/eks/variables.tf'])
    for module in ["eks", "connectivity"]:
        text = texts[f"modules/{module}/main.tf"]
        assert re.search(r'http_tokens\s*=\s*"required"', text)
        assert re.search(r'http_put_response_hop_limit\s*=\s*1', text)
        assert re.search(r'encrypted\s*=\s*true', text)
    data = texts["modules/data/main.tf"]
    for pattern in [r"storage_encrypted\s*=\s*true", r"publicly_accessible\s*=\s*false", r"multi_az\s*=\s*true", r"backup_retention_period\s*=\s*14", r"AtRestEncryptionEnabled\s*=\s*true", r"TransitEncryptionEnabled\s*=\s*true"]:
        assert re.search(pattern, data)
    assert '"ON"' in data and '"noeviction"' in data
    assert 'aws_secretsmanager_secret_version' not in combined
    assert 'data "aws_secretsmanager_secret_version"' not in combined
    assert 'secret_string' not in combined
    assert 'aws_ec2_instance_type_offerings' in combined
    assert 'use_lockfile = true' in (TF / "stack/backend.hcl.example").read_text()
    assert not re.search(r'(endpoint_public_access|publicly_accessible|associate_public_ip_address|map_public_ip_on_launch)\s*=\s*true', combined)
    identity = texts["modules/identity/main.tf"]
    secrets = re.search(r'secrets\s*=\s*toset\(\[(.*?)\]\)', identity).group(1)
    assert len(re.findall(r'"[^"]+"', secrets)) == 11


def test_subnets_are_nonoverlapping_inside_fixed_vpc():
    network = (TF / "modules/network/main.tf").read_text()
    subnets = [ip_network(c) for c in re.findall(r'"(10\.40\.[0-9.]+/(?:19|24|28))"', network)]
    assert len(subnets) == 12
    vpc = ip_network("10.40.0.0/16")
    assert all(s.subnet_of(vpc) for s in subnets)
    assert all(not a.overlaps(b) for index, a in enumerate(subnets) for b in subnets[index + 1:])


def test_platform_gpu_taints_spot_zero_encryption_and_manual_sync():
    if not shutil.which("kubectl"):
        pytest.skip("kubectl unavailable: offline platform render requires kubectl kustomize")
    text = subprocess.run(["kubectl", "kustomize", str(ROOT / "infrastructure/aws/platform")], capture_output=True, text=True, check=True).stdout
    docs = [d for d in yaml.safe_load_all(text) if d]
    for name in ["gpu-l40s", "gpu-l40s-spot"]:
        pool = one(docs, "NodePool", name)["spec"]
        assert pool["template"]["spec"]["taints"] == [{"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}]
        assert pool["disruption"]["consolidationPolicy"] == "WhenEmpty"
        assert pool["disruption"]["consolidateAfter"] == "10m"
        assert pool["limits"]["nvidia.com/gpu"] == ("0" if name.endswith("spot") else "4")
    for d in docs:
        if d["kind"] == "EC2NodeClass":
            assert d["spec"]["metadataOptions"]["httpTokens"] == "required"
            assert d["spec"]["metadataOptions"]["httpPutResponseHopLimit"] == 1
            assert all(b["ebs"]["encrypted"] for b in d["spec"]["blockDeviceMappings"])
        if d["kind"] == "Application":
            assert "automated" not in d["spec"].get("syncPolicy", {})
    assert one(docs, "ClusterSecretStore", "rag-secrets")["spec"]["provider"]["aws"].get("auth") is None
