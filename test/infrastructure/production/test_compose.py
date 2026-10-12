"""Pin the production Compose file (M13 T21) to the rules it exists for.

``infrastructure/production/compose.yml`` is the one stack that runs on the
university server.  These tests read the YAML (and the tracked examples beside
it) and prove, without Docker, a network or any runtime env file:

* only the API publishes a port, on an operator-supplied host address that
  cannot silently default to every interface;
* our MariaDB, both Redis instances and Qdrant publish nothing and sit on the
  internal ``backend`` network only;
* every long-running service restarts, is health-checked, is resource-bounded,
  rotates its logs and runs without new privileges or default capabilities;
* each application service carries the right ``RAG_RUN_MODE`` -- checked
  through ``DatabaseSettings`` itself, the code that reads it;
* production values replace the isolated ones (signed auth, ``production``,
  no plain-HTTP allowance, no ``raven.localhost``), checked through the
  gateway's own settings validator as well;
* no secret value is written in the Compose file or the tracked examples.
"""
from __future__ import annotations

from ipaddress import ip_address
from pathlib import Path
import re

import pytest
import yaml

from scr.DB.config import (
    API_MODE,
    JOB_DISPATCHER_MODE,
    LIBRARY_WORKER_MODE,
    DatabaseSettings,
)
from scr.gpu_modal.gateway.config import GatewaySettings


_ROOT = Path(__file__).parents[3]
_PRODUCTION = _ROOT / "infrastructure" / "production"
_COMPOSE_PATH = _PRODUCTION / "compose.yml"
_ENV_EXAMPLE_PATH = _PRODUCTION / ".env.production.example"
_SECRETS_EXAMPLES = _PRODUCTION / "secrets.example"
_TEXT = _COMPOSE_PATH.read_text(encoding="utf-8")
_COMPOSE = yaml.safe_load(_TEXT)
_SERVICES: dict[str, dict] = _COMPOSE["services"]

_SUBSTITUTION = re.compile(r"\$\{(?P<name>[A-Z0-9_]+)(?:(?P<op>:-|:\?|-|\?)(?P<arg>[^}]*))?\}")

LONG_RUNNING = {
    "api": "2g",
    "dispatcher": "1g",
    "library-worker": "3g",
    "gateway": "512m",
    "mariadb-rag": "2g",
    "redis": "256m",
    "auth-replay": "256m",
    "qdrant": "4g",
}
ONE_SHOTS = {"keys-init": "init", "originals-init": "init", "qdrant-init": "init", "migrate": "migrate"}
DATA_STORES = {"mariadb-rag", "redis", "auth-replay", "qdrant"}
APPLICATION = {"api", "dispatcher", "library-worker"}
READ_ONLY = {"api", "dispatcher", "gateway"}
RUN_MODES = {
    "api": API_MODE,
    "dispatcher": JOB_DISPATCHER_MODE,
    "library-worker": LIBRARY_WORKER_MODE,
    "qdrant-init": LIBRARY_WORKER_MODE,
    "migrate": API_MODE,
}
# Anchored at the end: RAVEN_CHAT_MAX_NEW_TOKENS or RAG_SECRETS_DIR are not secrets.
SECRET_NAME = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEYS?|DATABASE_URL|_KEY)(_FILE)?$")


def _environment(service: str) -> dict[str, str]:
    environment = _SERVICES[service].get("environment") or {}
    assert isinstance(environment, dict), f"{service}: environment must be a mapping"
    return {str(key): str(value) for key, value in environment.items()}


def _example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    return values


def _render(value: str, values: dict[str, str]) -> str:
    """Interpolate like Compose does with the tracked example file."""

    def substitute(match: re.Match[str]) -> str:
        name, operator, argument = match.group("name"), match.group("op"), match.group("arg")
        if name in values:
            return values[name]
        if operator in {":-", "-"}:
            return argument or ""
        raise AssertionError(f"{name} is required but the example does not define it")

    return _SUBSTITUTION.sub(substitute, value)


def test_the_service_set_is_exactly_the_reviewed_one() -> None:
    assert set(_SERVICES) == set(LONG_RUNNING) | set(ONE_SHOTS)
    assert _COMPOSE["name"] == "rag-assistant"


def test_only_the_api_publishes_a_port_and_never_on_every_interface() -> None:
    with_ports = {name for name, service in _SERVICES.items() if service.get("ports")}
    assert with_ports == {"api"}
    assert not any("expose" in service for service in _SERVICES.values())
    assert not any(service.get("network_mode") == "host" for service in _SERVICES.values())
    (mapping,) = _SERVICES["api"]["ports"]
    assert isinstance(mapping, str)
    # host-ip:host-port:container-port, where host-ip is a *required* variable:
    # a missing value refuses to render instead of defaulting to 0.0.0.0.
    assert mapping.startswith("${RAG_API_BIND_IP:?"), mapping
    assert mapping.endswith(":8443")
    rendered = _render(mapping, _example_values())
    host, port, target = rendered.rsplit(":", 2)
    address = ip_address(host)
    assert not address.is_unspecified and not address.is_loopback
    assert address.is_private
    assert (port, target) == ("8443", "8443")


@pytest.mark.parametrize("service", sorted(DATA_STORES))
def test_data_stores_publish_nothing_and_live_on_the_internal_network_only(service: str) -> None:
    definition = _SERVICES[service]
    assert "ports" not in definition and "expose" not in definition
    assert definition["networks"] == ["backend"]


def test_backend_is_internal_and_only_egress_users_join_egress() -> None:
    networks = _COMPOSE["networks"]
    assert set(networks) == {"backend", "egress"}
    assert networks["backend"]["internal"] is True
    assert not networks["egress"].get("internal", False)
    on_egress = {name for name, service in _SERVICES.items() if "egress" in (service.get("networks") or [])}
    assert on_egress == {"api", "dispatcher", "library-worker", "gateway"}
    for name in ("keys-init", "originals-init"):
        assert _SERVICES[name]["network_mode"] == "none"


@pytest.mark.parametrize("service", sorted(LONG_RUNNING))
def test_every_long_running_service_is_bounded_and_supervised(service: str) -> None:
    definition = _SERVICES[service]
    assert "profiles" not in definition
    assert definition["restart"] == "unless-stopped"
    test = definition["healthcheck"]["test"]
    assert isinstance(test, list) and test[0] in {"CMD", "CMD-SHELL"} and len(test) > 1
    assert definition["mem_limit"] == LONG_RUNNING[service]
    assert float(definition["cpus"]) > 0
    assert int(definition["pids_limit"]) > 0


@pytest.mark.parametrize("service", sorted(_SERVICES))
def test_every_service_rotates_logs_and_drops_privileges(service: str) -> None:
    definition = _SERVICES[service]
    logging = definition["logging"]
    assert logging["driver"] == "json-file"
    assert logging["options"] == {"max-size": "50m", "max-file": "5"}
    assert "no-new-privileges:true" in definition["security_opt"]
    assert definition["cap_drop"] == ["ALL"]
    assert "privileged" not in definition
    assert set(definition.get("cap_add", [])) <= {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"}
    assert definition.get("mem_limit") and definition.get("pids_limit")


@pytest.mark.parametrize("service", sorted(READ_ONLY))
def test_api_dispatcher_and_gateway_run_on_a_read_only_root(service: str) -> None:
    definition = _SERVICES[service]
    assert definition["read_only"] is True
    assert any(entry.startswith("/tmp:") for entry in definition["tmpfs"])


@pytest.mark.parametrize("service", sorted(ONE_SHOTS))
def test_one_shots_are_explicit_profiles_and_never_restart(service: str) -> None:
    definition = _SERVICES[service]
    assert definition["profiles"] == [ONE_SHOTS[service]]
    assert definition["restart"] == "no"
    assert "healthcheck" not in definition


def test_no_long_running_service_depends_on_a_profiled_one_shot() -> None:
    for name in LONG_RUNNING:
        assert not set(_SERVICES[name].get("depends_on") or {}) & set(ONE_SHOTS), name


@pytest.mark.parametrize("service", sorted(_SERVICES))
def test_rag_run_mode_is_the_one_the_process_needs(service: str) -> None:
    environment = _environment(service)
    if service not in RUN_MODES:
        assert "RAG_RUN_MODE" not in environment
        return
    assert environment["RAG_RUN_MODE"] == RUN_MODES[service]
    settings = DatabaseSettings.from_environment(
        {
            "DATABASE_URL": "mysql+pymysql://synthetic:synthetic@mariadb-rag:3306/synthetic",
            "DATABASE_CONNECTION_MODE": environment.get("DATABASE_CONNECTION_MODE", "direct"),
            "RAG_RUN_MODE": environment["RAG_RUN_MODE"],
        },
        env_file=_ROOT / "does-not-exist.env",
    )
    assert settings.run_mode == RUN_MODES[service]


@pytest.mark.parametrize("service", sorted(APPLICATION | {"gateway", "migrate"}))
def test_production_values_replace_the_isolated_ones(service: str) -> None:
    environment = _environment(service)
    assert environment["RAVEN_SERVICE_AUTH_MODE"] == "signed"
    assert environment["RAVEN_SERVICE_AUTH_ENVIRONMENT"] == "production"
    assert environment["RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP"] == "false"
    assert environment["RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL"] == "redis://auth-replay:6379/0"
    for value in environment.values():
        assert "raven.localhost" not in value
        assert "isolated" not in value.lower()
        assert "raven-bridge" not in value
    if service == "gateway":
        assert environment["GATEWAY_ENVIRONMENT"] == "production"
        assert environment["GATEWAY_SERVICE_AUTH_MODE"] == "signed"
        assert environment["GATEWAY_READYZ_PROBE_UPSTREAMS"] == "false"
        return
    values = _example_values()
    assert environment["RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS"] == "0"
    assert environment["MODEL_GATEWAY_URL"] == "https://gateway:8443"
    for name in ("RAVEN_BRIDGE_CALLBACK_URL", "RAVEN_LIBRARY_IDENTITY_URL"):
        assert _render(environment[name], values).startswith("https://"), name
    assert "RAVEN_BRIDGE_CALLBACK_HOST" not in environment


def test_the_whole_file_names_no_isolated_host_or_insecure_switch() -> None:
    code = "\n".join(line.split("#", 1)[0] for line in _TEXT.splitlines())
    assert "raven.localhost" not in code
    assert not re.search(r"ALLOW_INSECURE_SAME_HOST_HTTP:\s*\"?true", code, re.IGNORECASE)
    assert ":latest" not in code


def test_tls_terminates_in_the_serving_processes() -> None:
    # Signed `production` refuses plain http/ws in both directions.
    for service in ("api", "gateway"):
        command = _SERVICES[service]["command"]
        assert "--ssl-certfile" in command and "--ssl-keyfile" in command
        assert "--no-proxy-headers" in command
        assert "https://127.0.0.1:8443/" in _SERVICES[service]["healthcheck"]["test"][-1]


def test_the_gateway_environment_passes_the_gateways_own_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    values = _example_values()
    for name, value in _environment("gateway").items():
        monkeypatch.setenv(name, _render(value, values))
    # Synthetic stand-ins for the gateway.env names; none is a real credential.
    monkeypatch.setenv("GATEWAY_API_KEYS", "g" * 48)
    monkeypatch.setenv("MODAL_PROXY_TOKEN", "synthetic-proxy-token")
    for name in ("MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL", "HYBRID_BGE_SERVER_URL"):
        monkeypatch.setenv(name, "https://synthetic.invalid")
    settings = GatewaySettings.from_env()
    assert (settings.environment, settings.service_auth_mode) == ("production", "signed")
    assert settings.service_auth_site == values["RAG_FRAPPE_SITE"]


@pytest.mark.parametrize("service", sorted(_SERVICES))
def test_no_secret_value_is_written_in_the_compose_file(service: str) -> None:
    for name, value in _environment(service).items():
        if not SECRET_NAME.search(name):
            continue
        # Only a path to a mounted file (MariaDB's *_FILE convention).
        assert name.endswith("_FILE") and value.startswith("/run/"), name


def test_secrets_come_from_the_secrets_directory_only() -> None:
    for name, secret in _COMPOSE["secrets"].items():
        assert secret["file"].startswith("${RAG_SECRETS_DIR:?"), name
    for name, service in _SERVICES.items():
        for entry in service.get("env_file") or []:
            assert entry["path"].startswith("${RAG_SECRETS_DIR:?"), name
    for name in APPLICATION:
        files = [entry["path"] for entry in _SERVICES[name]["env_file"]]
        assert files[0].endswith("/app.env")


def test_third_party_images_are_pinned_by_digest_and_ours_by_release_tag() -> None:
    digest = re.compile(r"@sha256:[0-9a-f]{64}$")
    for name, service in _SERVICES.items():
        image = service["image"]
        if "build" in service:
            assert image.startswith("${RAG_APP_IMAGE:?") or image.startswith("${RAG_GATEWAY_IMAGE:?"), name
        else:
            assert digest.search(image), f"{name}: {image}"
    values = _example_values()
    for name in ("RAG_APP_IMAGE", "RAG_GATEWAY_IMAGE"):
        assert not values[name].endswith(":latest") and ":" in values[name]


def test_the_example_defines_every_required_variable_and_no_secret() -> None:
    values = _example_values()
    required = {match.group("name") for match in _SUBSTITUTION.finditer(_TEXT) if match.group("op") == ":?"}
    referenced = {match.group("name") for match in _SUBSTITUTION.finditer(_TEXT)}
    assert required <= set(values), sorted(required - set(values))
    assert set(values) <= referenced, sorted(set(values) - referenced)
    assert not [name for name in values if SECRET_NAME.search(name)]
    assert values["RAG_SECRETS_DIR"].startswith("/")
    assert values["RAG_BENCH_BASE_URL"].startswith("https://")
    assert values["RAG_API_AUTHORITY"].endswith(":" + values["RAG_API_PORT"])


def test_the_secret_examples_name_variables_without_values() -> None:
    examples = sorted(_SECRETS_EXAMPLES.glob("*.env.example"))
    assert {path.name for path in examples} == {
        "app.env.example",
        "gateway.env.example",
        "qdrant.env.example",
        "langsmith.env.example",
    }
    for path in examples:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, _, value = line.partition("=")
            if name.endswith("_FILE"):
                assert value == "" or value.startswith("/run/"), f"{path.name}: {name}"
            elif SECRET_NAME.search(name):
                assert value == "", f"{path.name}: {name} must stay empty"


def test_the_operator_values_are_gitignored() -> None:
    ignored = (_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/infrastructure/production/.env.production" in ignored
    assert "/infrastructure/production/secrets/" in ignored
