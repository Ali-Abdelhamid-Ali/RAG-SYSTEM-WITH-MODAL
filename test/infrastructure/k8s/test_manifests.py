"""The prepared Kubernetes manifests keep the invariants the compose files keep.

Parsed as YAML only: nothing here contacts a cluster, renders a secret or reads
a runtime env file.  Where an invariant has an enforcement module, that module
is the oracle (CLAUDE.md section 6): the gateway's own ``plan_admission``, the
database layer's run-mode set, the query service's exported metric vocabulary
and the gateway's registered Prometheus series.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from prometheus_client import REGISTRY

import scr.gpu_modal.gateway.app  # noqa: F401  (registers every gateway series)
from scr.DB.config import _RUN_MODES
from scr.gpu_modal.gateway.config import GatewaySettings, plan_admission
from scr.gpu_modal.query_path_inference.serving_metrics import SGLANG_RELAYED_FAMILIES, WRAPPER_SERIES

ROOT = Path(__file__).resolve().parents[3]
K8S = ROOT / "infrastructure" / "k8s"
BASE = K8S / "base"
AUTOSCALING = K8S / "autoscaling"
GPU_POOL = AUTOSCALING / "gpu-pool"
GPU_COMPOSE = ROOT / "scr" / "gpu_modal" / "docker-compose.yml"
_COMPOSE_DEFAULT = re.compile(r"^\$\{(?P<name>[A-Z0-9_]+):-(?P<default>[^}]*)\}$")
_SECRET_NAME = re.compile(r"(TOKEN|SECRET|PASSWORD|API_KEY|API_KEYS|DATABASE_URL|REDIS_URL|SERVER_URL)$")


def _documents(directory: Path) -> list[dict]:
    documents: list[dict] = []
    for path in sorted(directory.glob("*.yaml")):
        if path.name == "kustomization.yaml":
            continue
        documents.extend(document for document in yaml.safe_load_all(path.read_text()) if document)
    return documents


def _by_kind(kind: str, directory: Path = BASE) -> dict[str, dict]:
    return {document["metadata"]["name"]: document for document in _documents(directory) if document.get("kind") == kind}


def _container(deployment: dict) -> dict:
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return container


def _env(deployment: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in _container(deployment).get("env", [])}


def test_the_base_kustomization_lists_every_base_file_and_excludes_autoscaling() -> None:
    kustomization = yaml.safe_load((BASE / "kustomization.yaml").read_text())
    files = {path.name for path in BASE.glob("*.yaml")} - {"kustomization.yaml"}
    assert set(kustomization["resources"]) == files
    assert not any("autoscaling" in resource for resource in kustomization["resources"])


def test_every_manifest_and_the_readme_say_prepared_not_applied() -> None:
    for path in [*BASE.glob("*.yaml"), *AUTOSCALING.glob("*.yaml"), *GPU_POOL.glob("*")]:
        assert "PREPARED" in path.read_text().splitlines()[0], path.name
    readme = (K8S / "README.md").read_text()
    assert readme.startswith("# Kubernetes manifests — PREPARED, NOT APPLIED")


def test_one_deployment_per_run_mode_using_the_database_layers_own_mode_set() -> None:
    deployments = _by_kind("Deployment")
    modes = {
        _env(deployment)["RAG_RUN_MODE"]["value"]
        for name, deployment in deployments.items()
        if name != "rag-gateway"
    }
    assert modes == set(_RUN_MODES)
    assert len(deployments) == len(_RUN_MODES) + 1  # plus the gateway


def test_the_gateway_divisor_equals_the_replica_count_and_rollouts_never_surge() -> None:
    gateway = _by_kind("Deployment")["rag-gateway"]
    assert gateway["spec"]["replicas"] == int(_env(gateway)["GATEWAY_REPLICAS"]["value"]) == 2
    assert gateway["spec"]["strategy"]["rollingUpdate"]["maxSurge"] == 0


def test_nothing_autoscales_the_gateway_or_the_library_worker() -> None:
    targets = {
        hpa["spec"]["scaleTargetRef"]["name"] for hpa in _by_kind("HorizontalPodAutoscaler", AUTOSCALING).values()
    }
    assert targets == {"rag-api"}
    assert not _by_kind("HorizontalPodAutoscaler")  # none in the base at all


def test_the_gateway_admission_plan_from_the_manifest_matches_the_compose_deployment(monkeypatch) -> None:
    """Oracle: the gateway's own validator, fed the manifest's environment."""

    for name, entry in _env(_by_kind("Deployment")["rag-gateway"]).items():
        if "value" in entry:
            monkeypatch.setenv(name, entry["value"])
        elif name.endswith("_URL") and "REDIS" not in name:
            monkeypatch.setenv(name, "https://query.example.invalid")
        elif "configMapKeyRef" in entry.get("valueFrom", {}):
            monkeypatch.setenv(name, "site.example.invalid")
        else:
            monkeypatch.setenv(name, "k" * 32)
    monkeypatch.setenv("MEDMO_SERVER_URL", "https://university--generation.modal.run")
    for key in ("BGE_SERVER_URL", "HYBRID_BGE_SERVER_URL", "RERANKER_SERVER_URL"):
        monkeypatch.setenv(key, "https://retrieval")
    settings = GatewaySettings.from_env()
    pool = next(pool for pool in plan_admission(settings).pools if pool.label == "chat")
    assert pool.label == "chat"
    assert (settings.replicas, pool.capacity, pool.interactive_reserve, pool.batch_ceiling) == (2, 4, 2, 2)
    assert settings.readyz_probe_upstreams is False


def test_gateway_admission_numbers_mirror_the_compose_defaults() -> None:
    compose = yaml.safe_load(GPU_COMPOSE.read_text())["services"]["gateway"]["environment"]
    manifest = {name: entry["value"] for name, entry in _env(_by_kind("Deployment")["rag-gateway"]).items() if "value" in entry}
    # Deliberate differences, each documented in gateway.yaml.
    deliberate = {"GATEWAY_READYZ_PROBE_UPSTREAMS"}
    compared = 0
    for name, raw in compose.items():
        match = _COMPOSE_DEFAULT.match(str(raw))
        if not name.startswith("GATEWAY_") or match is None or name in deliberate or name not in manifest:
            continue
        assert manifest[name] == match.group("default"), name
        compared += 1
    assert compared >= 20
    assert manifest["GATEWAY_READYZ_PROBE_UPSTREAMS"] == "false"


def test_gateway_probes_contact_nothing_upstream() -> None:
    container = _container(_by_kind("Deployment")["rag-gateway"])
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/healthz"


def test_the_library_worker_is_exactly_one_and_never_overlaps_a_successor() -> None:
    worker = _by_kind("Deployment")["rag-library-worker"]
    assert worker["spec"]["replicas"] == 1
    assert worker["spec"]["strategy"] == {"type": "Recreate"}


def test_the_stream_relay_is_held_at_zero_and_fails_loudly_if_scaled() -> None:
    relay = _by_kind("Deployment")["rag-stream-relay"]
    assert relay["spec"]["replicas"] == 0
    assert "sys.exit" in " ".join(_container(relay)["command"])


def test_the_api_readiness_probe_is_the_specified_one_and_no_stale_blocker_is_annotated() -> None:
    """P2-b made ``/v1/health/ready`` able to return 200 (2026-10-06).

    The ``readiness-blocked-by`` annotation recorded a blocker that no longer
    exists; a stale annotation is worse than none, so its absence is asserted
    rather than merely no longer required.
    """

    api = _by_kind("Deployment")["rag-api"]
    container = _container(api)
    assert container["livenessProbe"]["httpGet"]["path"] == "/v1/health/live"
    assert container["readinessProbe"]["httpGet"]["path"] == "/v1/health/ready"
    assert "rag-assistant/readiness-blocked-by" not in api["metadata"].get("annotations", {})
    assert api["spec"]["progressDeadlineSeconds"] > 0


def test_no_secret_value_appears_and_secret_names_come_only_from_secret_refs() -> None:
    assert not _by_kind("Secret")
    for name, deployment in _by_kind("Deployment").items():
        for env_name, entry in _env(deployment).items():
            if _SECRET_NAME.search(env_name):
                assert "secretKeyRef" in entry.get("valueFrom", {}), (name, env_name)
                assert not entry["valueFrom"]["secretKeyRef"].get("optional", False), (name, env_name)
    for config_map in _by_kind("ConfigMap").values():
        secretish = {key for key in config_map["data"] if _SECRET_NAME.search(key) and key != "MODEL_GATEWAY_URL"}
        assert not secretish, secretish


def test_no_application_process_receives_a_modal_url_or_the_proxy_token() -> None:
    for name, deployment in _by_kind("Deployment").items():
        if name == "rag-gateway":
            continue
        names = set(_env(deployment))
        assert not names & {"MODAL_PROXY_TOKEN", "MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL"}, name


def test_images_are_never_latest_and_processes_never_run_as_root() -> None:
    for name, deployment in _by_kind("Deployment").items():
        image = _container(deployment)["image"]
        assert not image.endswith(":latest") and ":" in image, name
        assert deployment["spec"]["template"]["spec"]["securityContext"]["runAsNonRoot"] is True, name


def test_unchosen_values_are_decision_markers_not_numbers() -> None:
    (hpa,) = _by_kind("HorizontalPodAutoscaler", AUTOSCALING).values()
    assert "DECISION REQUIRED" in hpa["spec"]["maxReplicas"]
    assert "DECISION REQUIRED" in hpa["spec"]["metrics"][0]["resource"]["target"]["averageUtilization"]
    assert hpa["spec"]["minReplicas"] == _by_kind("Deployment")["rag-api"]["spec"]["replicas"]
    (pvc,) = _by_kind("PersistentVolumeClaim").values()
    assert "DECISION REQUIRED" in pvc["spec"]["resources"]["requests"]["storage"]


# ---------------------------------------------------------------------------
# GPU pool: real SGLang 0.5.19 names only
# ---------------------------------------------------------------------------

_SUFFIXES = ("_bucket", "_count", "_sum", "_total")


def _family(name: str) -> str:
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _gateway_families() -> set[str]:
    return {metric.name for metric in REGISTRY.collect() if metric.name.startswith("gateway_")}


def test_every_metric_the_gpu_rules_read_is_one_the_stack_exports() -> None:
    rules = yaml.safe_load((GPU_POOL / "signals.rules.yml").read_text())
    expressions = " ".join(rule["expr"] for group in rules["groups"] for rule in group["rules"])
    sglang = {_family(name) for name in re.findall(r"\bsglang:[a-z_]+", expressions)}
    wrapper = set(re.findall(r"\brag_query_[a-z_]+", expressions))
    gateway = {_family(name) for name in re.findall(r"\bgateway_[a-z_]+", expressions)}
    assert sglang and wrapper and gateway
    assert sglang <= set(SGLANG_RELAYED_FAMILIES), sglang - set(SGLANG_RELAYED_FAMILIES)
    assert wrapper <= set(WRAPPER_SERIES), wrapper - set(WRAPPER_SERIES)
    assert gateway <= _gateway_families(), gateway - _gateway_families()


def test_the_policy_scales_on_recorded_leading_indicators_and_names_no_vllm_metric() -> None:
    policy = yaml.safe_load((GPU_POOL / "scaling-policy.yaml").read_text())
    rules = yaml.safe_load((GPU_POOL / "signals.rules.yml").read_text())
    recorded = {rule["record"] for group in rules["groups"] for rule in group["rules"]}
    assert policy["enabled"] is False and policy["status"] == "inert"
    for name, signal in policy["signals"].items():
        assert signal["series"] in recorded, name
        assert signal["source_metric"] in SGLANG_RELAYED_FAMILIES, name
    assert {signal["source_metric"] for signal in policy["signals"].values()} >= {
        "sglang:num_queue_reqs", "sglang:token_usage", "sglang:time_to_first_token_seconds",
    }
    text = (GPU_POOL / "scaling-policy.yaml").read_text() + (GPU_POOL / "signals.rules.yml").read_text()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for vllm in ("vllm:", "gpu_cache_usage", "num_requests_waiting\""):
        assert vllm not in code, vllm


@pytest.mark.parametrize("path", [BASE / "api.yaml", BASE / "gateway.yaml", BASE / "library-worker.yaml"])
def test_resource_requests_are_absent_rather_than_invented(path: Path) -> None:
    for document in yaml.safe_load_all(path.read_text()):
        if document and document["kind"] == "Deployment":
            assert "resources" not in _container(document)

from test.scr.gpu_modal.conftest import approved_manifest as approved_manifest  # noqa: E402, F401
