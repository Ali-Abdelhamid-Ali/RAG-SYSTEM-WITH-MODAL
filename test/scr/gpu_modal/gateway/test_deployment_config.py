"""The gateway's compose and Prometheus wiring agree with the code that reads it.

Parsed as YAML only: nothing here starts a container, renders a secret or
reads a runtime env file.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest
import yaml
from prometheus_client import REGISTRY

import scr.gpu_modal.gateway.app  # noqa: F401  (registers every gateway series)
from scr.gpu_modal.gateway.config import GatewaySettings, plan_admission

ROOT = Path(__file__).resolve().parents[4]
QUERY_OVERLAY = ROOT / "infrastructure" / "raven_isolated" / "query.gateway.activate.compose.yml"
GPU_COMPOSE = ROOT / "scr" / "gpu_modal" / "docker-compose.yml"
MONITORING = ROOT / "infrastructure" / "monitoring"
_DEFAULT = re.compile(r"^\$\{(?P<name>[A-Z0-9_]+)(:-(?P<default>[^}]*)|:\?[^}]*)?\}$")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _resolved(value: object, dummy: str) -> str:
    """Resolve ``${NAME:-default}`` to its default and ``${NAME:?...}`` to ``dummy``."""

    text = str(value)
    match = _DEFAULT.match(text)
    if match is None:
        return text
    return match.group("default") if match.group("default") is not None else dummy


@pytest.mark.parametrize(("path", "service"), [(QUERY_OVERLAY, "raven-isolated-query-gateway"), (GPU_COMPOSE, "gateway")])
def test_replica_count_and_admission_divisor_read_the_same_variable_and_default_to_two(path: Path, service: str) -> None:
    gateway = _load(path)["services"][service]
    replicas = gateway["deploy"]["replicas"]
    assert replicas == gateway["environment"]["GATEWAY_REPLICAS"]
    assert _resolved(replicas, "") == "2"
    assert "container_name" not in gateway


def test_the_query_overlay_defaults_form_one_shared_pool_with_coherent_per_replica_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _load(QUERY_OVERLAY)["services"]["raven-isolated-query-gateway"]["environment"]
    url_variables = {environment[name] for name in ("MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL", "HYBRID_BGE_SERVER_URL")}
    assert len({_DEFAULT.match(value).group("name") for value in url_variables}) == 1  # Phase 1: one upstream
    for name, value in environment.items():
        dummy = "https://query.example.invalid" if name.endswith("_URL") else "k" * 32
        monkeypatch.setenv(name, _resolved(value, dummy))
    for name in ("GATEWAY_SERVICE_AUTH_MODE", "GATEWAY_ENVIRONMENT", "GATEWAY_SERVICE_AUTH_SITE"):
        monkeypatch.setenv(name, environment[name])

    settings = GatewaySettings.from_env()
    (pool,) = plan_admission(settings).pools
    assert pool.label == "chat+embedding+hybrid+rerank"
    assert pool.readiness_path == "/readyz"
    assert (settings.replicas, pool.capacity, pool.interactive_reserve, pool.batch_ceiling) == (2, 4, 2, 2)
    assert settings.request_timeout_seconds == 600


def test_prometheus_discovers_every_gateway_replica_by_dns_and_the_gpu_free_variant_does_not() -> None:
    jobs = {job["job_name"]: job for job in _load(MONITORING / "prometheus.yml")["scrape_configs"]}
    gateway = jobs["model-gateway"]
    assert gateway["metrics_path"] == "/metrics"
    names = {name for config in gateway["dns_sd_configs"] for name in config["names"]}
    assert names == {"raven-isolated-query-gateway", "raven-isolated-gateway"}
    assert {config["type"] for config in gateway["dns_sd_configs"]} == {"A"}
    assert {config["port"] for config in gateway["dns_sd_configs"]} == {8000}
    assert "static_configs" not in gateway  # a static name would sample one random replica
    gpu_free = {job["job_name"] for job in _load(MONITORING / "prometheus.gpu-free.yml")["scrape_configs"]}
    assert "model-gateway" not in gpu_free
    prometheus = _load(MONITORING / "compose.yml")["services"]["rag-prometheus"]
    assert "raven-isolated" in prometheus["networks"]


def test_every_gateway_series_an_alert_names_is_one_the_gateway_exports() -> None:
    exported = {metric.name for metric in REGISTRY.collect() if metric.name.startswith("gateway_")}
    rules = [rule for group in _load(MONITORING / "alerts.yml")["groups"] for rule in group["rules"]]
    referenced = {
        name.removesuffix("_total")
        for rule in rules
        for name in re.findall(r"\b(gateway_[a-z_]+)\b", rule["expr"])
    }
    assert referenced
    assert referenced <= exported, referenced - exported


def test_production_compose_uses_one_worker_budget_setting_and_checks_argv():
    from scr.gpu_modal.gateway.app import _validate_worker_count
    gateway = _load(ROOT / 'infrastructure/production/compose.yml')['services']['gateway']
    command = gateway['command']
    workers = command[command.index('--workers') + 1]
    assert workers == gateway['environment']['GATEWAY_REPLICAS']
    assert workers == gateway['environment']['GATEWAY_EXPECTED_WORKERS']
    _validate_worker_count(2, 2, ['uvicorn', 'gateway.app:app', '--workers', '2'])
    with pytest.raises(ValueError):
        _validate_worker_count(2, 2, ['uvicorn', 'gateway.app:app', '--workers', '3'])
    with pytest.raises(ValueError):
        _validate_worker_count(2, 2, ['uvicorn', 'gateway.app:app'])
