"""Offline deployment contracts: Compose parity, restricted pods, and traffic paths.

No test reads runtime env files, uses kubeconfig, or contacts a Kubernetes API.
Kustomize is executed as a local renderer, without kubectl apply/diff/get.
"""
from __future__ import annotations

import ast
import ipaddress
import json
import re
import subprocess
import shutil
from functools import lru_cache
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
K8S = ROOT / "infrastructure/k8s"
COMPOSE = yaml.safe_load((ROOT / "infrastructure/production/compose.yml").read_text())
OVERLAYS = sorted(p.parent.name for p in (K8S / "overlays").glob("*/kustomization.yaml")
                  if p.parent.name not in {"local-k3s", "server-shadow"})
APP_SERVICES = ("api", "dispatcher", "raven-inbox", "library-worker", "gateway")
DATA_SERVICES = {"mariadb-rag": 3306, "redis": 6379, "auth-replay": 6379, "qdrant": 6333}
NAME = "app.kubernetes.io/name"
# These settings are intentionally adapted to Kubernetes, and independently checked below.
ENV_DIFFERENCES = {
    "RAG_METRICS_ENABLED": "Compose observability is opt-in (it needs the metrics token from the observability overlay); Kubernetes always ships the stack.",
    "RAG_METRICS_BIND": "Compose binds loopback until the observability overlay; Kubernetes scrapes pods over the network policy.",
    "RAG_OTEL_EXPORT": "Compose exports traces only with the observability overlay; Kubernetes sends them to the in-cluster collector.",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "The collector is a Compose service name there and a monitoring-namespace Service here.",
    "DB_POOL_SIZE": "Kubernetes distributes the global 200-connection budget across maximum replicas.",
    "DB_MAX_OVERFLOW": "Unbounded per-pod overflow would exceed the Compose database capacity during scaling.",
    "RAG_API_THREADS": "Thread concurrency follows the smaller per-pod API pool; aggregate capacity comes from HPA replicas.",
    "GATEWAY_REPLICAS": "Kustomize derives Deployment, HPA, and admission divisor from gateway-scale.",
    "MEDMO_SERVER_URL": "GPU overlay routes to the TLS standalone llm-d proxy.",
    "BGE_SERVER_URL": "GPU overlay uses the same co-resident dense/sparse embedding backend.",
    "RERANKER_SERVER_URL": "GPU overlay uses the same co-resident reranker backend.",
    "HYBRID_BGE_SERVER_URL": "GPU overlay uses the same co-resident hybrid backend.",
    "RAVEN_GPU_SCALE_ENABLED": "KEDA owns local GPU replicas, replacing Modal scale hints.",
    "GATEWAY_RETRIEVAL_READINESS_PATH": "Co-resident local runtime exposes /readyz.",
}
ENV_FILE_EXCEPTIONS = {
    "RAVEN_BRIDGE_CALLBACK_TOKEN": "Retired bridge is disabled by the owner; REST never uses this credential.",
    "RAVEN_LMS_SYNC_PRINCIPAL": "Legacy signed LMS principal; REST uses the read-only Frappe key file.",
}


@lru_cache(maxsize=None)
def render(overlay: str) -> tuple[dict, ...]:
    result = subprocess.run(["kubectl", "kustomize", str(K8S / "overlays" / overlay)],
                            check=True, text=True, capture_output=True)
    return tuple(d for d in yaml.safe_load_all(result.stdout) if d)


def by_kind(documents, kind):
    return {d["metadata"]["name"]: d for d in documents if d["kind"] == kind}


def workloads(documents):
    for d in documents:
        if d["kind"] in {"Deployment", "StatefulSet", "Job"}:
            yield d, d["spec"]["template"]["spec"]
        elif d["kind"] == "CronJob":
            yield d, d["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def env_values(docs, deployment):
    cms = by_kind(docs, "ConfigMap")
    c = deployment["spec"]["template"]["spec"]["containers"][0]
    values = {}
    for source in c.get("envFrom", []):
        if "configMapRef" in source:
            values.update(cms[source["configMapRef"]["name"]]["data"])
    values.update({e["name"]: e["value"] for e in c.get("env", []) if "value" in e})
    return values


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_render_and_namespace_layout(overlay):
    docs = render(overlay)
    names = set(by_kind(docs, "Namespace"))
    assert names == ({"rag-assistant", "rag-data"} if overlay == "dev" else {"rag-assistant", "monitoring", "monitoring-nodes"})
    for ns in by_kind(docs, "Namespace").values():
        for mode in ("enforce", "audit", "warn"):
            expected = "privileged" if ns["metadata"]["name"] == "monitoring-nodes" else "restricted"
            assert ns["metadata"]["labels"][f"pod-security.kubernetes.io/{mode}"] == expected
    identities = [(d["apiVersion"], d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]) for d in docs]
    assert len(identities) == len(set(identities))


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_restricted_context_every_regular_and_init_container(overlay):
    docs = render(overlay)
    accounts = by_kind(docs, "ServiceAccount")
    for d, p in workloads(docs):
        assert p["automountServiceAccountToken"] is False
        assert p["serviceAccountName"] in accounts
        assert accounts[p["serviceAccountName"]]["automountServiceAccountToken"] is False
        assert p["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
        assert not any(p.get(k, False) for k in ("hostNetwork", "hostPID", "hostIPC"))
        for c in p["containers"] + p.get("initContainers", []):
            context = c["securityContext"]
            assert context["runAsNonRoot"] is True, (d["metadata"]["name"], c["name"])
            assert context["runAsUser"] > 0
            assert context["readOnlyRootFilesystem"] is True
            assert context["allowPrivilegeEscalation"] is False
            assert context["capabilities"] == {"drop": ["ALL"]}
            assert context["seccompProfile"] == {"type": "RuntimeDefault"}
            assert not context.get("privileged", False)
            assert all(c["resources"][bound][key] for bound in ("requests", "limits") for key in ("cpu", "memory"))
            assert any(m["mountPath"] == "/tmp" for m in c["volumeMounts"])
            assert not re.search(r":(?:latest|main|unpinned)(?:@|$)", c["image"])
            assert "@sha256:" in c["image"] or ":" in c["image"].rsplit("/", 1)[-1]


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_every_deployment_has_health_resources_disruption_and_placement(overlay):
    docs = render(overlay)
    pdbs = by_kind(docs, "PodDisruptionBudget")
    for name, d in by_kind(docs, "Deployment").items():
        p = d["spec"]["template"]["spec"]
        assert name in pdbs
        assert pdbs[name]["spec"]["unhealthyPodEvictionPolicy"] == "AlwaysAllow"
        assert p["terminationGracePeriodSeconds"] >= 60
        assert p["affinity"]["podAntiAffinity"]
        assert {s["topologyKey"] for s in p["topologySpreadConstraints"]} == {"kubernetes.io/hostname", "topology.kubernetes.io/zone"}
        for c in p["containers"]:
            assert all(c.get(k) for k in ("startupProbe", "livenessProbe", "readinessProbe", "resources"))
            assert c["lifecycle"]["preStop"]["sleep"]["seconds"] > 0
    for n in APP_SERVICES:
        d = by_kind(docs, "Deployment")[n]
        assert d["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == int(COMPOSE["services"][n]["stop_grace_period"][:-1])


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_no_secret_values_and_modal_is_held_only_by_gateway(overlay):
    docs = render(overlay)
    assert bool(by_kind(docs, "Secret")) == (overlay == "dev")
    for d in by_kind(docs, "Secret").values():
        assert not d.get("data") and not d.get("stringData")
    for secret in by_kind(docs, "ExternalSecret").values():
        assert not secret["spec"].get("dataFrom")
        assert not secret["spec"]["target"].get("template", {}).get("data")
        assert all(set(e) == {"secretKey", "remoteRef"} for e in secret["spec"]["data"])
    for d, p in workloads(docs):
        for c in p["containers"] + p.get("initContainers", []):
            for e in c.get("env", []):
                if e["name"] in {"DATABASE_URL", "MODAL_PROXY_TOKEN", "GATEWAY_API_KEYS", "MODEL_GATEWAY_API_KEY", "QUEUE_METRICS_DATABASE_URL"}:
                    assert "secretKeyRef" in e.get("valueFrom", {}), e["name"]
            if d["metadata"]["name"] != "gateway":
                assert not any(s.get("secretRef", {}).get("name") in {"rag-gateway-env", "rag-llmd-client"} for s in c.get("envFrom", []))
                assert not ({e["name"] for e in c.get("env", [])} & {"MODAL_PROXY_TOKEN", "MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL"})
    for cm in by_kind(docs, "ConfigMap").values():
        assert not set(cm.get("data", {})) & {"DATABASE_URL", "MODAL_PROXY_TOKEN", "GATEWAY_API_KEYS", "MODEL_GATEWAY_API_KEY"}


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_every_compose_environment_key_and_resolved_default_is_preserved(overlay):
    docs = render(overlay)
    configs = by_kind(docs, "ConfigMap")
    for n in (*APP_SERVICES, "migrate", "qdrant-init"):
        values = configs[n + "-config"]["data"]
        for key, raw in COMPOSE["services"][n].get("environment", {}).items():
            assert key in values, (overlay, n, key)
            match = re.fullmatch(r"\$\{[A-Z0-9_]+:-([^}]*)\}", str(raw))
            expected = match[1] if match else str(raw)
            if ":?" not in expected and key not in ENV_DIFFERENCES:
                assert values[key] == expected, (overlay, n, key)
        assert all(isinstance(v, str) for v in values.values())
    # AST extraction reads source names, never env files or generated secret values.
    tree = ast.parse((ROOT / "tools/production/prepare_secrets.py").read_text())
    app_keys = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "APP_ENV_NAMES" for t in node.targets))
    available = {entry["secretKey"] for s in by_kind(docs, "ExternalSecret").values() for entry in s["spec"]["data"]}
    if overlay == "dev":
        available = {e["name"] for _, p in workloads(docs) for c in p["containers"] for e in c.get("env", []) if "secretKeyRef" in e.get("valueFrom", {})}
    assert set(app_keys) <= available | set(ENV_FILE_EXCEPTIONS)
    assert configs["api-config"]["data"]["RAVEN_INTEGRATION_MODE"] == "rest"
    assert configs["api-config"]["data"]["RAVEN_STREAM_ENABLED"] == "false"
    assert "stream-relay" not in by_kind(docs, "Deployment")


def test_gateway_expected_workers_matches_one_process_per_pod():
    for overlay in OVERLAYS:
        docs = render(overlay)
        assert by_kind(docs, "ConfigMap")["gateway-config"]["data"]["GATEWAY_EXPECTED_WORKERS"] == "1"


def test_validation_rejects_empty_kubeconform_summary(tmp_path):
    import os

    script = (K8S / "tools/validate.sh").read_text()
    root = tmp_path / "infrastructure/k8s"
    (root / "tools").mkdir(parents=True)
    (root / "overlays/staging").mkdir(parents=True)
    (root / "overlays/staging/kustomization.yaml").write_text("")
    (root / "tools/validate.sh").write_text(script)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "kubectl": "printf 'apiVersion: v1\\nkind: ConfigMap\\n'",
        "docker": "printf 'Summary: 0 resource found in 1 file - Valid: 0, Invalid: 0, Errors: 0, Skipped: 0\\n'",
        "fake-python": "printf 'tests passed\\n'",
    }.items():
        executable = bindir / name
        executable.write_text("#!/bin/sh\n" + body + "\n")
        executable.chmod(0o755)
    result = subprocess.run(["bash", str(root / "tools/validate.sh")], text=True, capture_output=True,
                            env={**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                                 "PYTEST_PYTHON": str(bindir / "fake-python")})
    assert result.returncode != 0
    assert "0 resource" in result.stdout + result.stderr


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_gateway_divisor_and_hpa_have_one_source_and_no_surge(overlay):
    docs = render(overlay)
    d = by_kind(docs, "Deployment")["gateway"]
    h = by_kind(docs, "HorizontalPodAutoscaler")["gateway"]
    r = int(by_kind(docs, "ConfigMap")["gateway-scale"]["data"]["replicas"])
    assert d["spec"]["replicas"] == int(env_values(docs, d)["GATEWAY_REPLICAS"]) == r
    settings = by_kind(docs, "ConfigMap")["gateway-scale"]["data"]
    assert h["spec"]["minReplicas"] == int(settings["min-replicas"])
    assert h["spec"]["maxReplicas"] == int(settings["max-replicas"])
    assert h["spec"]["minReplicas"] <= r <= h["spec"]["maxReplicas"]
    assert h["spec"]["minReplicas"] < h["spec"]["maxReplicas"]
    assert h["spec"]["scaleTargetRef"] == {"apiVersion": "k8s.bdc.internal/v1alpha1", "kind": "GatewayCapacity", "name": "gateway"}
    assert by_kind(docs, "GatewayCapacity")["gateway"]["spec"]["replicas"] == r
    assert d["spec"]["template"]["spec"]["readinessGates"] == [{"conditionType": "k8s.bdc.internal/gateway-admitted"}]
    assert d["spec"]["strategy"]["rollingUpdate"]["maxSurge"] == 0
    assert env_values(docs, d)["GATEWAY_READYZ_PROBE_UPSTREAMS"] == "false"
    assert all("/healthz" in str(d["spec"]["template"]["spec"]["containers"][0][key]) for key in ("startupProbe", "livenessProbe", "readinessProbe"))
    assert env_values(docs, d)["GATEWAY_POOL_MAX_INFLIGHT"] == "400"


def test_replica_change_replaces_all_gateway_consumers(tmp_path):
    shutil.copytree(K8S / "base", tmp_path / "base")
    shutil.copytree(K8S / "components/autoscaling", tmp_path / "components/autoscaling")
    shutil.copytree(K8S / "components/gateway-capacity", tmp_path / "components/gateway-capacity")
    source = tmp_path / "base/gateway-scale.yaml"
    config = yaml.safe_load(source.read_text())
    config["data"]["replicas"] = "4"
    source.write_text(yaml.safe_dump(config))
    (tmp_path / "kustomization.yaml").write_text(yaml.safe_dump({
        "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
        "resources": ["base"], "components": ["components/gateway-capacity", "components/autoscaling"],
    }))
    result = subprocess.run(["kubectl", "kustomize", str(tmp_path)], capture_output=True, text=True, check=True)
    docs = tuple(d for d in yaml.safe_load_all(result.stdout) if d)
    deployment = by_kind(docs, "Deployment")["gateway"]
    hpa = by_kind(docs, "HorizontalPodAutoscaler")["gateway"]
    assert deployment["spec"]["replicas"] == 4
    assert env_values(docs, deployment)["GATEWAY_REPLICAS"] == "4"
    assert by_kind(docs, "GatewayCapacity")["gateway"]["spec"]["replicas"] == 4
    assert hpa["spec"]["minReplicas"] == 2 and hpa["spec"]["maxReplicas"] == 8


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_scaling_zero_does_not_stop_lms_and_does_not_lose_active_jobs(overlay):
    docs = render(overlay)
    so = by_kind(docs, "ScaledObject")["library-worker"]["spec"]
    assert so["minReplicaCount"] == 0 and so["maxReplicaCount"] == 1
    assert so["cooldownPeriod"] >= 720
    mysql = next(t for t in so["triggers"] if t["type"] == "mysql")
    assert "rag_library_jobs" in mysql["metadata"]["query"] and "processing" in mysql["metadata"]["query"]
    assert {t["type"] for t in so["triggers"]} == {"mysql"}
    cron = by_kind(docs, "CronJob")["lms-sync"]["spec"]
    assert cron["concurrencyPolicy"] == "Forbid" and cron["schedule"] == "*/5 * * * *"
    assert cron["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"] == ["python", "/opt/schedule/enqueue_lms.py"]
    worker = by_kind(docs, "Deployment")["library-worker"]
    assert worker["spec"]["strategy"] == {"type": "Recreate"}
    assert env_values(docs, worker)["RAVEN_LMS_SYNC_ENABLED"] == "true"
    schedule_code = next(c for c in by_kind(docs, "ConfigMap").values() if "enqueue_lms.py" in c.get("data", {}))["data"]["enqueue_lms.py"]
    assert "ensure_periodic_lms_sync" in schedule_code
    assert "request_full_sync" not in schedule_code
    inbox = by_kind(docs, "Deployment")["raven-inbox"]
    assert inbox["spec"]["replicas"] == 1 and inbox["spec"]["strategy"] == {"type": "Recreate"}
    assert worker["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]
    hpa_targets = {h["spec"]["scaleTargetRef"]["name"] for h in by_kind(docs, "HorizontalPodAutoscaler").values()}
    assert not hpa_targets & {"library-worker", "dispatcher", "medmo"}  # KEDA creates their HPAs.


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_persistence_and_managed_data_selection(overlay):
    docs = render(overlay)
    stores = by_kind(docs, "StatefulSet")
    if overlay in {"dev", "staging", "prod-stateful"}:
        assert set(stores) == set(DATA_SERVICES)
        for s in stores.values():
            assert s["spec"]["volumeClaimTemplates"]
            assert s["spec"]["persistentVolumeClaimRetentionPolicy"] == {"whenDeleted": "Retain", "whenScaled": "Retain"}
        command = stores["auth-replay"]["spec"]["template"]["spec"]["containers"][0]["command"]
        assert command[command.index("--appendonly") + 1] == "yes"
        assert command[command.index("--appendfsync") + 1] == "everysec"
    else:
        assert not stores
        for n in DATA_SERVICES:
            service = by_kind(docs, "Service")[n]
            assert service["spec"]["type"] == "ExternalName"
            assert not service["spec"].get("selector")
    for n in ("rag-library-originals", "rag-mobile-images", "rag-public-tokenizer"):
        assert by_kind(docs, "PersistentVolumeClaim")[n]["spec"]["accessModes"] == ["ReadWriteMany"]


def matches(selector, labels):
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for e in selector.get("matchExpressions", []):
        if e["operator"] == "In" and labels.get(e["key"]) not in e["values"]:
            return False
    return True


def allowed_egress(docs, source, target=None, port=8443, ip=None):
    namespaces = {n: d["metadata"]["labels"] | {"kubernetes.io/metadata.name": n} for n, d in by_kind(docs, "Namespace").items()}
    labels = source["spec"]["template"]["metadata"]["labels"]
    namespace = source["metadata"]["namespace"]
    for p in by_kind(docs, "NetworkPolicy").values():
        if p["metadata"]["namespace"] != namespace or not matches(p["spec"]["podSelector"], labels):
            continue
        for rule in p["spec"].get("egress", []):
            if rule.get("ports") and not any(v["port"] == port for v in rule["ports"]):
                continue
            for peer in rule.get("to", []):
                if ip and "ipBlock" in peer and ipaddress.ip_address(ip) in ipaddress.ip_network(peer["ipBlock"]["cidr"]):
                    return True
                if target and "podSelector" in peer:
                    tn = target["metadata"]["namespace"]
                    ns_match = matches(peer["namespaceSelector"], namespaces[tn]) if "namespaceSelector" in peer else tn == namespace
                    if ns_match and matches(peer["podSelector"], target["spec"]["template"]["metadata"]["labels"]):
                        return True
    return False


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_default_deny_and_compose_network_edges(overlay):
    docs = render(overlay)
    policies = by_kind(docs, "NetworkPolicy")
    deny = policies["default-deny"]["spec"]
    assert deny["podSelector"] == {} and deny["ingress"] == deny["egress"] == []
    assert set(deny["policyTypes"]) == {"Ingress", "Egress"}
    deployments = by_kind(docs, "Deployment")
    api, gateway = deployments["api"], deployments["gateway"]
    assert allowed_egress(docs, api, gateway)
    assert allowed_egress(docs, api, ip="192.0.2.20", port=443)
    assert not allowed_egress(docs, api, ip="1.1.1.1", port=443)
    assert not allowed_egress(docs, api, ip="192.0.2.30", port=3128)
    assert not allowed_egress(docs, gateway, ip="192.0.2.20", port=443)
    assert not allowed_egress(docs, gateway, ip="1.1.1.1", port=443)
    if overlay == "gpu-llm-d":
        assert not allowed_egress(docs, gateway, ip="192.0.2.30", port=3128)
        assert allowed_egress(docs, gateway, deployments["medmo-epp"])
        assert allowed_egress(docs, deployments["medmo-epp"], deployments["medmo"], 8080)
        assert not allowed_egress(docs, api, deployments["medmo"], 8080)
    else:
        assert allowed_egress(docs, gateway, ip="192.0.2.30", port=3128)
    for p in policies.values():
        for rule in p["spec"].get("egress", []):
            assert all(peer.get("ipBlock", {}).get("cidr") != "0.0.0.0/0" for peer in rule.get("to", []))
    ingress = by_kind(docs, "Ingress")["api-internal"]
    assert ingress["spec"]["ingressClassName"] == "nginx-internal"
    assert ingress["metadata"]["annotations"]["nginx.ingress.kubernetes.io/whitelist-source-range"] == "192.0.2.20/32"
    for service in by_kind(docs, "Service").values():
        assert service["spec"].get("type", "ClusterIP") in {"ClusterIP", "ExternalName"}


def test_metrics_use_real_exported_names_and_zero_safe_queries():
    docs = render("gpu-llm-d")
    monitors = by_kind(docs, "ServiceMonitor")
    assert set(APP_SERVICES) <= set(monitors)
    for name in APP_SERVICES:
        assert monitors[name]["spec"]["endpoints"][0]["path"] == "/metrics"
    assert by_kind(docs, "PodMonitor")["medmo"]["spec"]["podMetricsEndpoints"][0]["path"] == "/metrics"
    scaler = by_kind(docs, "ScaledObject")["medmo"]["spec"]
    assert scaler["minReplicaCount"] == 0
    assert {t["type"] for t in scaler["triggers"]} == {"prometheus", "mysql"}
    assert "llm_d_epp_inflight_requests" in scaler["triggers"][0]["metadata"]["query"]
    assert "rag_chat_jobs" in scaler["triggers"][1]["metadata"]["query"]
    assert "processing" in scaler["triggers"][1]["metadata"]["query"]
    metrics = (ROOT / "scr/gpu_modal/gateway/telemetry.py").read_text()
    assert '"gateway_circuit_state"' in metrics
    expressions = str(by_kind(docs, "PrometheusRule"))
    assert "gateway_circuit_state" in expressions and "sglang:token_usage" in expressions
    assert "rag_backup_last_success_timestamp_seconds" in expressions


def test_gaie_schema_router_tls_gpu_and_profile_contracts():
    docs = render("gpu-llm-d")
    pool = by_kind(docs, "InferencePool")["medmo"]
    assert pool["apiVersion"] == "inference.networking.k8s.io/v1"
    assert pool["spec"]["targetPorts"] == [{"number": 8080}]
    assert pool["spec"]["endpointPickerRef"]["name"] == "medmo-epp"
    assert pool["spec"]["endpointPickerRef"]["failureMode"] == "FailClose"
    assert json.loads((K8S / "schemas/inference.networking.k8s.io/inferencepool_v1.json").read_text())["properties"]["spec"]["additionalProperties"] is False
    deploy = by_kind(docs, "Deployment")["medmo"]
    pod = deploy["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"nvidia.com/gpu.product": "NVIDIA-L40S"}
    assert pod["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] == 1
    tree = ast.parse((ROOT / "scr/gpu_modal/query_path_inference/profiles.py").read_text())
    profiles = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "PROFILES")
    env = by_kind(docs, "ConfigMap")["medmo-config"]["data"]
    for field, value in profiles["burst-3500"].items():
        assert env["RAG_QUERY_" + field.upper()] == value
    envoy = yaml.safe_load(by_kind(docs, "ConfigMap")["envoy"]["data"]["envoy.yaml"])
    listener = next(l for l in envoy["static_resources"]["listeners"] if l["address"]["socket_address"]["port_value"] == 8443)
    assert listener["filter_chains"][0]["transport_socket"]["name"] == "envoy.transport_sockets.tls"
    epp = by_kind(docs, "Deployment")["medmo-epp"]["spec"]["template"]["spec"]
    assert any("serviceAccountToken" in source for v in epp["volumes"] if "projected" in v for source in v["projected"]["sources"])
    assert all("serviceaccount" not in m["mountPath"] for c in epp["containers"] if c["name"] != "epp" for m in c["volumeMounts"])
    assert not by_kind(docs, "ClusterRoleBinding")


def test_optional_vpa_and_digest_admission():
    vpas = by_kind(render("prod-vpa"), "VerticalPodAutoscaler")
    assert vpas and all(v["spec"]["updatePolicy"]["updateMode"] == "Off" for v in vpas.values())
    policy = by_kind(render("prod-policy"), "ClusterPolicy")["rag-image-and-pod-security"]
    assert policy["spec"]["validationFailureAction"] == "Enforce"
    assert "*@sha256:*" in str(policy)
    assert "restricted" in str(policy)
    for hpa in by_kind(render("prod-request-rate"), "HorizontalPodAutoscaler").values():
        assert {m["type"] for m in hpa["spec"]["metrics"]} == {"Resource", "Pods"}


def test_jobs_storage_and_init_equivalents():
    docs = render("prod")
    jobs = by_kind(docs, "Job")
    assert set(jobs) == {"migrate", "qdrant-init"}
    for name, job in jobs.items():
        assert job["spec"]["ttlSecondsAfterFinished"] > 0
        assert job["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "-1"
        assert job["spec"]["template"]["spec"]["containers"][0]["command"] == COMPOSE["services"][name]["command"]
    for name, d in by_kind(docs, "Deployment").items():
        if name in {"api", "dispatcher", "raven-inbox", "library-worker"}:
            assert "keys-init" in {c["name"] for c in d["spec"]["template"]["spec"]["initContainers"]}
        if name in {"api", "raven-inbox", "library-worker"}:
            assert "originals-init" in {c["name"] for c in d["spec"]["template"]["spec"]["initContainers"]}


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_data_environment_and_resources_match_compose_or_are_managed(overlay):
    docs = render(overlay)
    configs = by_kind(docs, "ConfigMap")
    stores = by_kind(docs, "StatefulSet")
    managed_exceptions = {
        "mariadb-rag": "Managed database owns MARIADB_DATABASE/USER/password file paths/AUTO_UPGRADE; application DSN is external.",
        "qdrant": "Managed provider owns telemetry and snapshot filesystem settings; application URL and API key remain configured.",
        "redis": "No Compose environment; managed persistence/eviction contract is required in README.",
        "auth-replay": "No Compose environment; provider must enforce AOF/everysec/noeviction as documented.",
    }
    for name in DATA_SERVICES:
        if name not in stores:
            assert name in managed_exceptions
            continue
        for key, raw in COMPOSE["services"][name].get("environment", {}).items():
            assert key in configs[name + "-config"]["data"]
            match = re.fullmatch(r"\$\{[A-Z0-9_]+:-([^}]*)\}", str(raw))
            assert configs[name + "-config"]["data"][key] == (match[1] if match else str(raw))
    deployments = by_kind(docs, "Deployment")
    expected_memory = {"api": "3Gi", "dispatcher": "2Gi", "raven-inbox": "1Gi", "library-worker": "3Gi", "gateway": "1Gi"}
    for name in APP_SERVICES:
        container = deployments[name]["spec"]["template"]["spec"]["containers"][0]
        assert container["resources"]["limits"]["memory"] == expected_memory[name]
        assert container["resources"]["limits"]["cpu"] == ("1" if name == "raven-inbox" else "2")
    scale = configs["dispatcher-scale"]["data"]
    assert deployments["dispatcher"]["spec"]["replicas"] == int(scale["replicas"])
    scaler = by_kind(docs, "ScaledObject")["dispatcher"]["spec"]
    assert scaler["minReplicaCount"] == int(scale["replicas"])
    assert scaler["maxReplicaCount"] == int(scale["max-replicas"])


def test_argo_waves_create_dependencies_before_the_jobs():
    docs = render("prod-stateful")
    waves = lambda d: int(d["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave", "0"))
    assert all(waves(d) == -10 for d in by_kind(docs, "Namespace").values())
    for kind in ("ServiceAccount", "ConfigMap", "Service", "NetworkPolicy", "PersistentVolumeClaim"):
        assert all(waves(d) <= -4 for d in by_kind(docs, kind).values())
    assert all(waves(d) == -3 for d in by_kind(docs, "StatefulSet").values())
    assert all(waves(d) == -1 for d in by_kind(docs, "Job").values())


def test_capacity_controller_has_narrow_rbac_a_lease_and_no_secret_access():
    docs = render("prod")
    role = by_kind(docs, "Role")["gateway-capacity"]
    assert all("secrets" not in r["resources"] for r in role["rules"])
    assert all(not set(r["verbs"]) & {"create", "delete", "update", "*"} for r in role["rules"])
    assert next(r for r in role["rules"] if r["resources"] == ["deployments"])["resourceNames"] == ["gateway"]
    assert next(r for r in role["rules"] if r["resources"] == ["leases"])["resourceNames"] == ["gateway-capacity"]
    assert by_kind(docs, "Lease")["gateway-capacity"]["spec"]["leaseDurationSeconds"] == 90
    crd = by_kind(docs, "CustomResourceDefinition")["gatewaycapacities.k8s.bdc.internal"]
    scale = crd["spec"]["versions"][0]["subresources"]["scale"]
    assert scale == {"specReplicasPath": ".spec.replicas", "statusReplicasPath": ".status.replicas", "labelSelectorPath": ".status.selector"}
    assert by_kind(docs, "Deployment")["gateway-capacity"]["spec"]["strategy"] == {"type": "Recreate"}


@pytest.mark.parametrize("overlay", OVERLAYS)
def test_sql_connection_envelope_includes_maxima_and_draining_replicas(overlay):
    docs = render(overlay)
    configs = by_kind(docs, "ConfigMap")
    budget = configs["database-capacity"]["data"]
    api_pool = int(configs["api-config"]["data"]["DB_POOL_SIZE"]) + int(configs["api-config"]["data"]["DB_MAX_OVERFLOW"])
    dispatcher_pool = int(configs["dispatcher-config"]["data"]["DB_POOL_SIZE"]) + int(configs["dispatcher-config"]["data"]["DB_MAX_OVERFLOW"])
    api_max = by_kind(docs, "HorizontalPodAutoscaler")["api"]["spec"]["maxReplicas"]
    dispatcher_max = by_kind(docs, "ScaledObject")["dispatcher"]["spec"]["maxReplicaCount"]
    inbox_pool = sum(int(configs["raven-inbox-config"]["data"][k]) for k in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW"))
    worker_pool = sum(int(configs["library-worker-config"]["data"][k]) for k in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW"))
    # Rolling workloads may retain one old generation while new processes start.
    # Inbox/worker are Recreate. Reserve covers exporter replicas, scaler SQL,
    # enqueue/migration/health/monitoring and operator sessions.
    maximum = 2 * (api_max * api_pool + dispatcher_max * dispatcher_pool) + inbox_pool + worker_pool + int(budget["reserved-connections"])
    assert maximum <= int(budget["max-connections"])
    assert int(budget["reserved-connections"]) >= 20
    assert int(configs["api-config"]["data"]["RAG_API_THREADS"]) == api_pool
    for hpa in by_kind(docs, "HorizontalPodAutoscaler").values():
        assert hpa["spec"]["metrics"][0]["resource"]["target"] == {"type": "AverageValue", "averageValue": "700m"}
    for store in by_kind(docs, "StatefulSet").values():
        if store["metadata"]["name"] == "mariadb-rag":
            args = store["spec"]["template"]["spec"]["containers"][0]["args"]
            assert "--max-connections=" + budget["max-connections"] in args
