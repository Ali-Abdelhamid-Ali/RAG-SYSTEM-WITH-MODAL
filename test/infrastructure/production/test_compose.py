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
* no secret value is written in the Compose file or the tracked examples;
* the API and dispatcher environment passes the delivery validator and the
  library gate (``require_library_deployment_environment``, B5, which closed
  O1), and RUNBOOK.md's ``library_gate_ready`` preflight greps for the gate
  the code really has;
* RUNBOOK.md's commands match the code and the Compose file: the Alembic
  version table, no hard-coded database name or API port, a DOCKER-USER rule
  that cannot drop the bench's replies, host-protection rules that come first,
  a rollback that removes only our rules, and the password-file ordering.
"""
from __future__ import annotations

import ast
from ipaddress import ip_address, ip_network
from pathlib import Path
import re
from types import SimpleNamespace
import traceback

import pytest
import yaml

from scr.DB.config import (
    API_MODE,
    JOB_DISPATCHER_MODE,
    LIBRARY_WORKER_MODE,
    DatabaseSettings,
)
from scr.gpu_modal.gateway.config import GatewaySettings
from scr.integrations import library_access, raven_job_service
from scr.integrations.lms_contract import validate_lms_sync_principal
from scr.integrations.lms_reader import LmsReaderSettings
from scr.integrations.lms_sync_app import build_lms_sync, install_lms_sync_requester
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.shared.env_flags import library_manual_upload_enabled_from_environment, library_runtime_enabled_from_environment
from scr.stores.library.lms_sync import LmsSyncSettings


_ROOT = Path(__file__).parents[3]
_PRODUCTION = _ROOT / "infrastructure" / "production"
_COMPOSE_PATH = _PRODUCTION / "compose.yml"
_ENV_EXAMPLE_PATH = _PRODUCTION / ".env.production.example"
_SECRETS_EXAMPLES = _PRODUCTION / "secrets.example"
_RUNBOOK = (_PRODUCTION / "RUNBOOK.md").read_text(encoding="utf-8")
_BASH_BLOCKS = "\n".join(re.findall(r"```bash\n(.*?)```", _RUNBOOK, re.DOTALL))
_TEXT = _COMPOSE_PATH.read_text(encoding="utf-8")
_COMPOSE = yaml.safe_load(_TEXT)
_SERVICES: dict[str, dict] = _COMPOSE["services"]

_SUBSTITUTION = re.compile(r"\$\{(?P<name>[A-Z0-9_]+)(?:(?P<op>:-|:\?|-|\?)(?P<arg>[^}]*))?\}")

# Capacity plan 2026-11-09: api, dispatcher, gateway and redis grew for 300
# questions at once; each is ${RAG_*:-default}, rendered like Compose does.
LONG_RUNNING = {
    "api": "3g",
    "dispatcher": "2g",
    "raven-inbox": "1g",
    "library-worker": "3g",
    "gateway": "1g",
    "mariadb-rag": "2g",
    "redis": "640m",
    "auth-replay": "256m",
    "qdrant": "4g",
}
ONE_SHOTS = {"keys-init": "init", "originals-init": "init", "migrate": "migrate"}
# One-shot steps a plain `up -d` runs because long-running services wait for
# them (library.activate.compose.yml's boot order).  No profile: a dependency
# on a profiled service makes the whole project invalid for `up -d`.
STARTUP_STEPS = {"qdrant-init"}
_ISOLATED = _ROOT / "infrastructure" / "raven_isolated"
DATA_STORES = {"mariadb-rag", "redis", "auth-replay", "qdrant"}
APPLICATION = {"api", "dispatcher", "raven-inbox", "library-worker"}
READ_ONLY = {"api", "dispatcher", "raven-inbox", "gateway"}
RUN_MODES = {
    "api": API_MODE,
    # The inbox runs the API's lifespan (scr/raven_inbox.py).
    "raven-inbox": API_MODE,
    "dispatcher": JOB_DISPATCHER_MODE,
    "library-worker": LIBRARY_WORKER_MODE,
    "retirement": LIBRARY_WORKER_MODE,
    "qdrant-init": LIBRARY_WORKER_MODE,
    "migrate": API_MODE,
}
# Anchored at the end: RAVEN_CHAT_MAX_NEW_TOKENS or RAG_SECRETS_DIR are not secrets.
_SYNTHETIC_PRINCIPAL = "rag-lms-sync-0123456789abcdef0123456789abcdef@service.invalid"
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
    assert set(_SERVICES) == set(LONG_RUNNING) | set(ONE_SHOTS) | STARTUP_STEPS | {"retirement"}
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
    # The opt-in retirement worker reads/deletes the existing LangSmith project.
    assert on_egress == {"api", "dispatcher", "raven-inbox", "library-worker", "gateway", "retirement"}
    for name in ("keys-init", "originals-init"):
        assert _SERVICES[name]["network_mode"] == "none"


@pytest.mark.parametrize("service", sorted(LONG_RUNNING))
def test_every_long_running_service_is_bounded_and_supervised(service: str) -> None:
    definition = _SERVICES[service]
    assert "profiles" not in definition
    assert definition["restart"] == "unless-stopped"
    test = definition["healthcheck"]["test"]
    assert isinstance(test, list) and test[0] in {"CMD", "CMD-SHELL"} and len(test) > 1
    values = _example_values()
    assert _render(str(definition["mem_limit"]), values) == LONG_RUNNING[service]
    assert float(_render(str(definition["cpus"]), values)) > 0
    assert int(_render(str(definition["pids_limit"]), values)) > 0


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


def test_every_dependency_of_an_unprofiled_service_is_unprofiled() -> None:
    """`docker compose up -d` refuses a project in which an enabled service
    depends on one its profile disables ("depends on undefined service")."""

    checked = 0
    for name, definition in _SERVICES.items():
        if definition.get("profiles"):
            continue
        for dependency in definition.get("depends_on") or {}:
            assert not _SERVICES[dependency].get("profiles"), (name, dependency)
            checked += 1
    assert checked >= 15


@pytest.mark.parametrize("service", sorted(STARTUP_STEPS))
def test_startup_steps_run_once_per_up_and_never_restart(service: str) -> None:
    definition = _SERVICES[service]
    assert "profiles" not in definition
    assert definition["restart"] == "no"
    assert "healthcheck" not in definition


@pytest.mark.parametrize("service", sorted(APPLICATION))
def test_the_application_starts_only_after_qdrant_init_completed(service: str) -> None:
    """verify_ready is read-only and refuses until every collection and payload
    index (lesson_ref and component since 20261017) exists, so the services
    that read or write the library wait for the provisioning step, exactly as
    library.activate.compose.yml makes the isolated ones wait."""

    depends_on = _SERVICES[service]["depends_on"]
    assert depends_on["qdrant-init"] == {"condition": "service_completed_successfully"}
    assert depends_on["qdrant"] == {"condition": "service_healthy"}
    if service == "raven-inbox":
        return  # rest mode only (2026-11-03): no isolated library-overlay counterpart
    isolated = yaml.safe_load((_ISOLATED / "library.activate.compose.yml").read_text(encoding="utf-8"))
    counterpart = {
        "api": "raven-isolated-api",
        "dispatcher": "rag-chat-native-dispatcher",
        "library-worker": "raven-library-worker",
    }[service]
    assert isolated["services"][counterpart]["depends_on"]["raven-library-qdrant-init"] == {
        "condition": "service_completed_successfully"
    }


def test_qdrant_init_provisions_the_hybrid_collections_after_qdrant_is_healthy() -> None:
    definition = _SERVICES["qdrant-init"]
    assert definition["command"] == ["python", "-m", "scr.stores.library.worker", "--provision-qdrant"]
    assert definition["depends_on"] == {"qdrant": {"condition": "service_healthy"}}
    environment = _environment("qdrant-init")
    assert environment["RAVEN_LIBRARY_HYBRID_ENABLED"] == "true"
    # The same hybrid policy the services run: provisioning dense only while
    # the dispatcher verifies the hybrid indexes is a refused start (the
    # isolated stack hit it on 2026-10-12).  A literal, so app.env (an
    # env_file, which `environment` overrides) cannot flip it.
    for service in sorted(APPLICATION):
        assert _environment(service)["RAVEN_LIBRARY_HYBRID_ENABLED"] == environment["RAVEN_LIBRARY_HYBRID_ENABLED"], service
    assert _SERVICES["qdrant-init"]["environment"]["RAVEN_LIBRARY_HYBRID_ENABLED"] == "true"
    assert environment["RAVEN_LIBRARY_QDRANT_URL"] == _environment("api")["RAVEN_LIBRARY_QDRANT_URL"]


def test_migrate_stays_explicit_and_nothing_waits_for_it() -> None:
    """The API never runs DDL at startup; a migration needs a backup first
    (RUNBOOK.md §2.6), so it is never a dependency of `up -d`."""

    assert _SERVICES["migrate"]["profiles"] == ["migrate"]
    for name, definition in _SERVICES.items():
        assert "migrate" not in (definition.get("depends_on") or {}), name


_POLICY_OVERLAY = yaml.safe_load(
    (_ISOLATED / "library.hybrid.policy.activate.compose.yml").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("service", ["api", "dispatcher"])
def test_the_query_policy_is_the_isolated_overlays_literally(service: str) -> None:
    policy = {
        str(key): str(value)
        for key, value in _POLICY_OVERLAY["services"]["raven-isolated-api"]["environment"].items()
    }
    assert policy["RAVEN_LIBRARY_RERANK_CANDIDATES"] == "20"
    # Owner decision (2026-11-02): keep and neighbour seeds come from the code
    # default (5, seeds = keep), the single source; no compose file pins them.
    assert "RAVEN_LIBRARY_RERANK_KEEP" not in policy
    assert "RAVEN_LIBRARY_NEIGHBOR_SEEDS" not in policy
    environment = _environment(service)
    assert "RAVEN_LIBRARY_RERANK_KEEP" not in environment
    assert "RAVEN_LIBRARY_NEIGHBOR_SEEDS" not in environment
    values = _example_values()
    for name, value in policy.items():
        # The rerank timeout is ${RAG_LIBRARY_RERANK_TIMEOUT_SECONDS:-20} for
        # the capacity measurement (plan 2026-11-09); its default is the overlay's.
        assert _render(environment.get(name, ""), values) == value, name
    # Every RAVEN_LIBRARY_ query-policy name production sets is one the overlay
    # sets too, so a retired or extra switch cannot linger here.
    policy_names = {
        name
        for name in environment
        if name.startswith(("RAVEN_LIBRARY_RERANK", "RAVEN_LIBRARY_NEIGHBOR", "RAVEN_LIBRARY_DIVERSITY",
                            "RAVEN_LIBRARY_QUERY_REWRITE", "RAVEN_LIBRARY_DENSE_CALIBRATION"))
    }
    assert policy_names == {name for name in policy if name != "RAVEN_LIBRARY_HYBRID_ENABLED"}
    assert "RAVEN_LIBRARY_NEIGHBORS_ENABLED" not in environment
    assert "RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256" not in environment


@pytest.mark.parametrize("service", ["api", "dispatcher"])
def test_the_runtime_reads_this_environment_as_the_20_5_5_cycle(
    service: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the composition-time reader, which also refuses the retired
    neighbour gate -- so the probe must refuse once that gate is switched on."""

    for name, value in _environment(service).items():
        monkeypatch.setenv(name, value)
    policy = raven_job_service._library_post_processing_policy()
    assert (policy.rerank_candidates, policy.rerank_keep, policy.neighbor_seeds) == (20, 8, 8)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "true")
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEIGHBORS_ENABLED is retired"):
        raven_job_service._library_post_processing_policy()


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
    # 2026-11-03: the standard Frappe REST API only, never a bridge.
    assert environment["RAVEN_INTEGRATION_MODE"] == "rest"
    assert _render(environment["FRAPPE_REST_BASE_URL"], values).startswith("https://")
    assert environment["FRAPPE_REST_ASSISTANT_KEY_FILE"].startswith("/run/rag-secrets/")
    assert environment["FRAPPE_REST_SERVICE_KEY_FILE"].startswith("/run/rag-secrets/")
    assert not [name for name in environment if name.startswith(("RAVEN_BRIDGE_", "RAVEN_STREAM_REDIS", "RAVEN_LIBRARY_IDENTITY_URL"))]
    if service != "migrate":  # DDL only, it calls no Frappe
        assert _SERVICES[service].get("extra_hosts"), "Frappe is reached by name, pinned to RAG_FRAPPE_HOST_ENTRY"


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
    # M13 P2: ours have no build section (the server never builds) and never
    # pull; a third-party pin may be overridden only by the release's alias
    # (tools/production/build_release.sh proves the alias is the pinned image).
    digest = re.compile(r"^\$\{RAG_[A-Z0-9_]+_IMAGE:-[^}@]+@sha256:[0-9a-f]{64}\}$")
    for name, service in _SERVICES.items():
        image = service["image"]
        assert "build" not in service, name
        if image.startswith("${RAG_APP_IMAGE:?") or image.startswith("${RAG_GATEWAY_IMAGE:?"):
            assert service["pull_policy"] == "never", name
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
    assert values["RAG_FRAPPE_BASE_URL"].startswith("https://")
    assert "RAG_BENCH_BASE_URL" not in values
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


def test_both_networks_have_fixed_distinct_subnets_the_firewall_can_name() -> None:
    values = _example_values()
    subnets = {}
    for name in ("backend", "egress"):
        (config,) = _COMPOSE["networks"][name]["ipam"]["config"]
        subnets[name] = ip_network(_render(config["subnet"], values))
        assert subnets[name].is_private, name
    assert not subnets["backend"].overlaps(subnets["egress"])
    assert {"RAG_BACKEND_SUBNET", "RAG_EGRESS_SUBNET"} <= set(values)


def _apply_environment(service: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = _example_values()
    rendered = {name: _render(value, values) for name, value in _environment(service).items()}
    rendered.update(RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD="true")
    for name, value in rendered.items():
        monkeypatch.setenv(name, value)
    return rendered


@pytest.mark.parametrize("service", ["api", "dispatcher", "raven-inbox", "library-worker"])
def test_the_frappe_rest_settings_accept_this_environment(
    service: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """2026-11-03: every Frappe caller parses the REST settings from this file (key files stubbed)."""
    from scr.integrations.frappe_rest.settings import FrappeRestSettings

    rendered = _apply_environment(service, monkeypatch)
    settings = FrappeRestSettings.from_environment()
    assert settings.base_url == rendered["FRAPPE_REST_BASE_URL"] and settings.base_url.startswith("https://")
    assert str(settings.assistant_key_file) == "/run/rag-secrets/frappe-assistant.key"
    assert settings.identity_cache_seconds == 300


class _PastTheGate(Exception):
    """Raised by the first step after the environment gate; proves it was passed."""


def _stop(*_args: object, **_kwargs: object) -> None:
    raise _PastTheGate


def _probe_the_library_gate(service: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rendered = _apply_environment(service, monkeypatch)
    assert library_runtime_enabled_from_environment()
    site = rendered["RAVEN_CHAT_SITE"]
    if service == "api":
        # Past the gate: an existing root, a session factory, then the identity settings.
        monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
        app = SimpleNamespace(
            state=SimpleNamespace(raven_chat_session_factory=lambda: None, raven_chat_settings=SimpleNamespace(site=site))
        )
        # Production runs rest mode: the identity client is the composition root's.
        library_access.initialize_isolated_library_runtime(
            app, identity_client_factory=_stop, integration_mode=rendered["RAVEN_INTEGRATION_MODE"]
        )
    else:
        # The first statement after the gate and its imports.
        monkeypatch.setattr(raven_job_service, "_local_query_model_settings", _stop)
        raven_job_service.compose_native_library_context(
            session_factory=lambda: None, service_auth_settings=None, expected_site=site,
            integration_mode=rendered["RAVEN_INTEGRATION_MODE"],
        )


@pytest.mark.parametrize("service", ["api", "dispatcher"])
def test_the_gate_probe_is_not_vacuous(service: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Control for the production test below: with ``isolated`` the probe
    # reaches the step after the gate too, so a probe that never reached it
    # (a broken stub, a moved first step) cannot pass either test vacuously.
    real_setenv = monkeypatch.setenv

    def setenv(name: str, value: str, prepend: str | None = None) -> None:
        if name == "RAVEN_SERVICE_AUTH_ENVIRONMENT":
            value = "isolated"
        real_setenv(name, value, prepend)

    monkeypatch.setattr(monkeypatch, "setenv", setenv)
    with pytest.raises(_PastTheGate):
        _probe_the_library_gate(service, monkeypatch, tmp_path)


@pytest.mark.parametrize("service", ["api", "dispatcher"])
def test_the_library_gate_accepts_this_production_environment(
    service: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(_PastTheGate):
        _probe_the_library_gate(service, monkeypatch, tmp_path)


@pytest.mark.parametrize(
    ("name", "value", "refusal"),
    [
        ("RAVEN_SERVICE_AUTH_MODE", "development", "requires RAVEN_SERVICE_AUTH_MODE=signed"),
        (
            "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP",
            "true",
            "refuses RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP",
        ),
        (
            "RAVEN_SERVICE_AUTH_ENVIRONMENT",
            "development",
            "explicitly isolated or signed production deployment",
        ),
    ],
)
@pytest.mark.parametrize("service", ["api", "dispatcher"])
def test_the_library_gate_refuses_this_environment_weakened(
    service: str,
    name: str,
    value: str,
    refusal: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The same probe, one value weakened: the gate stops it before the next step,
    # so the production test above passes because of what this file sets.
    real_setenv = monkeypatch.setenv

    def setenv(variable: str, setting: str, prepend: str | None = None) -> None:
        real_setenv(variable, value if variable == name else setting, prepend)

    monkeypatch.setattr(monkeypatch, "setenv", setenv)
    # The exact refusal of require_library_deployment_environment for this
    # weakened value, so an unrelated RuntimeError (or a ServiceAuth
    # configuration error, a RuntimeError subclass) cannot pass the test.
    with pytest.raises(RuntimeError, match=re.escape(refusal)) as refused:
        _probe_the_library_gate(service, monkeypatch, tmp_path)
    assert type(refused.value) is RuntimeError
    frames = [frame.name for frame in traceback.extract_tb(refused.value.__traceback__)]
    assert frames[-1] == "require_library_deployment_environment"


def test_the_runbook_preflight_greps_for_the_gate_the_code_has() -> None:
    # library_gate_ready (§2.7) refuses `up -d` on a release older than the
    # production library gate.  If the code renamed the gate, the preflight
    # would refuse a good release; so each probe must be text the code has.
    probes = {
        "library_access.py": "def require_library_deployment_environment",
        "raven_job_service.py": "require_library_deployment_environment()",
    }
    # M13 P2: the server holds no source, so the probe greps inside the
    # release's application image (release.env's RAG_APP_IMAGE).
    for module, needle in probes.items():
        assert f"-qF '{needle}' /app/scr/integrations/{module}" in _RUNBOOK, module
        assert needle in (_ROOT / "scr" / "integrations" / module).read_text(encoding="utf-8"), module
    assert "img=$(release_value RAG_APP_IMAGE)" in _BASH_BLOCKS
    assert "library_gate_ready && dc up -d" in _BASH_BLOCKS
    # A bare whole-stack `up -d` would skip the preflight.
    assert re.search(r"^dc up -d\s*(#|$)", _BASH_BLOCKS, re.MULTILINE) is None
    # The upgrade (§4) and the rollback (§6) steps go through the same preflight.
    assert _RUNBOOK.count("`library_gate_ready && dc up -d` (§2.7)") == 2
    # The closed blocker's crash-loop warning and its old preflight are gone.
    assert "o1_closed" not in _RUNBOOK
    assert "| O1 |" not in _RUNBOOK


def test_the_runbook_reads_the_alembic_version_table_the_migrations_write() -> None:
    tree = ast.parse((_ROOT / "alembic" / "env.py").read_text(encoding="utf-8"))
    (table,) = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "VERSION_TABLE" for target in node.targets)
    ]
    assert f"`$MARIADB_DATABASE\\`.{table}" in _BASH_BLOCKS
    assert re.search(r"(?<![a-z_])alembic_version", _BASH_BLOCKS) is None


def test_the_runbook_names_no_fixed_database_or_api_port() -> None:
    values = _example_values()
    for literal in (values["RAG_DB_NAME"], values["RAG_DB_USER"], values["RAG_API_PORT"]):
        assert literal not in _BASH_BLOCKS, literal
    assert '--databases "$MARIADB_DATABASE"' in _BASH_BLOCKS


def test_the_runbook_firewall_keeps_the_bench_replies_and_comes_first() -> None:
    (api_match,) = re.findall(r'^API_MATCH="([^"]*)"$', _BASH_BLOCKS, re.MULTILINE)
    assert "--ctdir ORIGINAL" in api_match
    assert "--ctorigdst $RAG_API_BIND_IP" in api_match
    assert "--ctorigdstport $RAG_API_PORT" in api_match
    assert "! -s $BENCH_IP -j DROP" in api_match
    for name in ("RAG_API_BIND_IP", "RAG_API_PORT", "BENCH_IP", "RAG_EGRESS_SUBNET", "RAG_BACKEND_SUBNET"):
        assert f'"${{{name}:?}}"' in _BASH_BLOCKS, name
    # Host protection: both of our subnets, first in INPUT, never an appended ufw deny.
    # --ctstate NEW: replies to the host's own connections into our containers must still pass.
    for name in ("EGRESS", "BACKEND"):
        pattern = rf'^{name}_MATCH="-s \$RAG_{name}_SUBNET -m conntrack --ctstate NEW -j DROP"$'
        assert re.search(pattern, _BASH_BLOCKS, re.MULTILINE), name
    assert "iptables -I INPUT 1 $EGRESS_MATCH" in _BASH_BLOCKS
    assert "iptables -I INPUT 1 $BACKEND_MATCH" in _BASH_BLOCKS
    assert "iptables -I DOCKER-USER $API_MATCH" in _BASH_BLOCKS
    assert "ufw deny" not in _BASH_BLOCKS


def test_the_runbook_rollback_removes_only_our_rules() -> None:
    rollback = _RUNBOOK.split("### 3.1 ", 1)[1].split("### 3.2 ", 1)[0]
    assert "iptables-restore" not in _BASH_BLOCKS
    stop = rollback.index("docker compose --project-name rag-assistant")
    verify = rollback.index("docker ps --filter label=com.docker.compose.project=rag-assistant")
    retained = rollback.index("containers still running; firewall rules retained")
    deletes = [rollback.index(command) for command in (
        "iptables -D DOCKER-USER $API_MATCH",
        "iptables -D INPUT $EGRESS_MATCH",
        "iptables -D INPUT $BACKEND_MATCH",
    )]
    assert stop < verify < retained < min(deletes)
    assert "stop failed; firewall rules retained" in rollback
    assert "verification failed; firewall rules retained" in rollback
    assert 'sudo chown root:root "$d/rollback.sh"' in rollback
    assert 'sudo chmod 0700 "$d/rollback.sh"' in rollback
    assert "; true" not in rollback


def test_the_runbook_writes_database_url_before_handing_the_password_file_to_mariadb() -> None:
    # M13 P1: tools/production/prepare_secrets.py writes both password files and
    # builds DATABASE_URL from the app password (it is the only reader), so its
    # first run and its --final check come before the chown to MariaDB's UID.
    first_run = _BASH_BLOCKS.index('python3 "$P" "${ARGS[@]}"\n')
    final = _BASH_BLOCKS.index('python3 "$P" "${ARGS[@]}" --final')
    chown = _BASH_BLOCKS.index("sudo chown 999:999 files/mariadb-root-password files/mariadb-app-password")
    assert first_run < final < chown
    # It runs from the installed release (§2.2 sets R before `current` exists, §2.7).
    r_line = _BASH_BLOCKS.index("R=/opt/rag-assistant/releases/<commit>\n")
    p_line = _BASH_BLOCKS.index('P="$R/tools/production/prepare_secrets.py"')
    assert r_line < p_line < first_run
    assert (_ROOT / "tools" / "production" / "prepare_secrets.py").is_file()
    # The manual generation it replaced is gone.
    assert "gen > files/" not in _BASH_BLOCKS


def test_the_library_worker_runs_the_lms_capable_mode_and_its_healthcheck_follows() -> None:
    """M13 T12: ``scr.integrations.lms_sync_app`` is the worker plus the opt-in LMS sync."""

    definition = _SERVICES["library-worker"]
    assert definition["command"] == ["python", "-m", "tools.production.semantic_preflight", "--exec-worker"]
    gate = ast.parse((_ROOT / "tools/production/semantic_preflight.py").read_text())
    main = next(node for node in gate.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    calls = [node for node in ast.walk(main) if isinstance(node, ast.Call)]
    exec_call = next(node for node in calls if isinstance(node.func, ast.Attribute) and node.func.attr == "execv")
    # The gate execs the same LMS-capable worker after validation, preserving
    # the original process name and healthcheck rather than accepting any command.
    assert ast.unparse(exec_call.args[1]) == "[sys.executable, '-m', 'scr.integrations.lms_sync_app']"
    check_call = next(node for node in calls if isinstance(node.func, ast.Name) and node.func.id == "check")
    assert check_call.lineno < exec_call.lineno
    probe = definition["healthcheck"]["test"][-1]
    assert "b'scr.integrations.lms_sync_app'" in probe and "scr.stores.library.worker" not in probe


# --- M13: the LMS sync wiring (RUNBOOK.md §11) ------------------------------

_LMS_SYNC_WIRING = {
    "RAVEN_LMS_SYNC_ENABLED": "${RAG_LMS_SYNC_ENABLED:-true}",
    "RAVEN_LMS_SYNC_INTERVAL_SECONDS": "${RAG_LMS_SYNC_INTERVAL_SECONDS:-86400}",
    "RAVEN_LMS_CHANGE_POLL_ENABLED": "${RAG_LMS_CHANGE_POLL_ENABLED:-false}",
}


@pytest.mark.parametrize("service", ["api", "library-worker"])
def test_the_api_and_the_worker_read_one_lms_sync_switch_and_principal(service: str) -> None:
    # One definition in x-app-environment: the API's notify route and the
    # worker's sync can never be configured apart.
    shared = _COMPOSE["x-app-environment"]
    for name, reference in _LMS_SYNC_WIRING.items():
        assert shared[name] == reference, name
        assert _environment(service)[name] == reference, f"{service}: {name}"


def test_the_lms_sync_is_on_unless_the_operator_turns_it_off() -> None:
    """The owner's decision of 2026-10-13: the LMS sync is the primary library source."""

    values = {name: value for name, value in _example_values().items() if not name.startswith("RAG_LMS_SYNC_")}
    rendered = {name: _render(_environment("library-worker")[name], values) for name in _LMS_SYNC_WIRING}
    assert LmsSyncSettings.from_environment(rendered) == LmsSyncSettings(enabled=True, interval_seconds=86400)
    assert "RAVEN_LMS_SYNC_PRINCIPAL" not in rendered
    off = {**rendered, "RAVEN_LMS_SYNC_ENABLED": _render(_LMS_SYNC_WIRING["RAVEN_LMS_SYNC_ENABLED"], {"RAG_LMS_SYNC_ENABLED": "false"})}
    assert LmsSyncSettings.from_environment(off).enabled is False


def test_the_default_on_sync_without_a_principal_refuses_to_start_the_worker() -> None:
    """On by default, so an unset principal must stop the worker loudly (fail-closed), not sync nothing."""

    values = {name: value for name, value in _example_values().items() if not name.startswith("RAG_LMS_SYNC_")}
    rendered = {name: _render(value, values) for name, value in _environment("library-worker").items()}
    # review-fix-a: the principal signs the deleted bridge's reads, so only the
    # ``legacy_bridge`` mode requires it; ``rest`` (the default) reads LMS over
    # Frappe REST with the service account.
    rendered["RAVEN_INTEGRATION_MODE"] = "legacy_bridge"
    built: list[object] = []
    with pytest.raises(RuntimeError, match="RAVEN_LMS_SYNC_PRINCIPAL"):
        build_lms_sync(
            session_factory=lambda: None, originals=SimpleNamespace(), environ=rendered,
            reader_factory=lambda: built.append("reader"),
        )
    assert built == []
    # The generated app.env principal makes the same environment start.
    started = build_lms_sync(
        session_factory=lambda: None, originals=SimpleNamespace(),
        environ={**rendered, "RAVEN_LMS_SYNC_PRINCIPAL": _SYNTHETIC_PRINCIPAL},
        reader_factory=lambda: SimpleNamespace(),
    )
    assert started is not None and started[1] == 86400


# --- M13 (2026-10-13): manual uploads are a closed fallback in production ---

_MANUAL_UPLOAD_WIRING = "${RAG_LIBRARY_MANUAL_UPLOAD_ENABLED:-false}"


def test_manual_uploads_are_closed_by_default_and_only_the_api_reads_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _environment("api")["RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"] == _MANUAL_UPLOAD_WIRING
    assert "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED" not in _COMPOSE["x-app-environment"]
    for service in set(_SERVICES) - {"api"}:
        assert "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED" not in _environment(service), service
    # Unset in .env.production: closed.
    values = {name: value for name, value in _example_values().items() if name != "RAG_LIBRARY_MANUAL_UPLOAD_ENABLED"}
    monkeypatch.setenv("RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED", _render(_MANUAL_UPLOAD_WIRING, values))
    assert library_manual_upload_enabled_from_environment() is False
    # The example says the same, explicitly.
    assert _example_values()["RAG_LIBRARY_MANUAL_UPLOAD_ENABLED"] == "false"
    _apply_environment("api", monkeypatch)
    assert library_manual_upload_enabled_from_environment() is False
    # And the documented way to open it temporarily works.
    monkeypatch.setenv("RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED", _render(_MANUAL_UPLOAD_WIRING, {"RAG_LIBRARY_MANUAL_UPLOAD_ENABLED": "true"}))
    assert library_manual_upload_enabled_from_environment() is True


def test_the_production_defaults_run_the_sync_and_close_manual_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both defaults at once, from this file's own values: the sync is on, the uploads are off."""

    values = {
        name: value for name, value in _example_values().items()
        if not name.startswith("RAG_LMS_SYNC_") and name != "RAG_LIBRARY_MANUAL_UPLOAD_ENABLED"
    }
    api = {name: _render(value, values) for name, value in _environment("api").items()}
    worker = {name: _render(value, values) for name, value in _environment("library-worker").items()}
    assert LmsSyncSettings.from_environment(api).enabled and LmsSyncSettings.from_environment(worker).enabled
    monkeypatch.setenv("RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED", api["RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"])
    assert library_manual_upload_enabled_from_environment() is False


def test_the_example_turns_the_lms_sync_on_and_app_env_supplies_the_principal() -> None:
    values = _example_values()
    rendered = {name: _render(_environment("library-worker")[name], values) for name in _LMS_SYNC_WIRING}
    assert LmsSyncSettings.from_environment(rendered) == LmsSyncSettings(
        enabled=True, interval_seconds=int(values["RAG_LMS_SYNC_INTERVAL_SECONDS"])
    )
    assert "RAG_LMS_SYNC_PRINCIPAL" not in values
    assert "RAVEN_LMS_SYNC_PRINCIPAL" not in rendered
    assert validate_lms_sync_principal(_SYNTHETIC_PRINCIPAL) == _SYNTHETIC_PRINCIPAL


# The signed bridge LMS reader tests were removed with the bridge (2026-11-03):
# rest mode reads the LMS with FrappeRestLmsReader and the service account,
# whose settings test_the_frappe_rest_settings_accept_this_environment parses.


def test_the_api_installs_the_notify_requester_from_this_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    rendered = _apply_environment("api", monkeypatch)
    app = SimpleNamespace(state=SimpleNamespace(raven_chat_session_factory=lambda: None, rag_library_runtime=object()))
    install_lms_sync_requester(app, environ=rendered)
    assert app.state.lms_sync_requester is not None
    rendered["RAVEN_LMS_SYNC_ENABLED"] = "false"
    install_lms_sync_requester(app, environ=rendered)
    assert app.state.lms_sync_requester is None


def test_the_runbook_documents_the_lms_sync_settings_on_both_sides() -> None:
    section = _RUNBOOK.split("## 11. ", 1)[1]
    for needle in (
        "raven_chat_bridge_lms_sync_principal",
        "set-config --parse raven_chat_bridge_enabled true",
        "raven_chat_service_url",
        "RAVEN_LMS_SYNC_PRINCIPAL",
        "RAG_LMS_SYNC_ENABLED=false",
        "tools/lms_sync",
        "lms_sync_job",
    ):
        assert needle in section, needle


def test_the_runbook_says_the_lms_sync_is_primary_and_manual_upload_a_closed_fallback() -> None:
    section = _RUNBOOK.split("## 11. ", 1)[1].split("\n## 12. ", 1)[0]
    for needle in (
        "**المصدر الأساسي للمكتبة هو المزامنة من الـLMS، والرفع اليدوي مسار احتياطي مقفول افتراضيًا**",
        "### 11.6 الرفع اليدوي",
        "RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=true",
        "RAG_LIBRARY_MANUAL_UPLOAD_ENABLED=false",
        "manual_upload_disabled",
        "RAG_LMS_SYNC_PRINCIPAL",
    ):
        assert needle in section, needle
    for operation in ("/v1/admin/academic-resources`", "/v1/admin/academic-resources/web", "/reindex", "/v1/data/documents"):
        assert operation in section, operation


@pytest.mark.parametrize("service", sorted(APPLICATION))
def test_lms_identity_and_student_policy_are_not_shadowed_by_compose(service: str) -> None:
    assert "RAVEN_LMS_SYNC_PRINCIPAL" not in _environment(service)
    assert "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD" not in _environment(service)
    assert any(entry["path"].endswith("/app.env") for entry in _SERVICES[service]["env_file"])


def test_the_runbook_documents_strict_policy_and_explicit_migration() -> None:
    for text in ("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", "raven_chat_bridge_require_student_record",
                 "raven_chat_bridge_revoke_student_access_on_uninstall", "dry_run is False",
                 "Website Settings", "M1", "M3", "L3", "L4", "L6", "migration صريح لاحق"):
        assert text in _RUNBOOK
    assert "MYSQL_PWD" not in _RUNBOOK


def test_no_production_service_can_run_any_bridge_path() -> None:
    """2026-11-04 (owner, strict): nothing in production depends on the old bridge.

    Every app service is pinned to ``rest`` with both legacy surfaces off, and
    no service carries a bridge URL, token, keyring or stream setting.  The
    on-demand LMS tool (``tools.lms_sync``) refuses any other mode, and the
    legacy routes mount only behind ``LEGACY_BRIDGE_ROUTES_ENABLED``
    (``test/scr/test_main.py``).
    """

    for name, service in _SERVICES.items():
        environment = _environment(name)
        assert not [key for key in environment if "BRIDGE" in key and key != "LEGACY_BRIDGE_ROUTES_ENABLED"], name
        assert not [key for key, value in environment.items() if "bridge" in str(value).lower()
                    and key != "LEGACY_BRIDGE_ROUTES_ENABLED"], name
        if "RAVEN_INTEGRATION_MODE" in environment:
            assert environment["RAVEN_INTEGRATION_MODE"] == "rest", name
            assert environment.get("LEGACY_BRIDGE_ROUTES_ENABLED") == "false", name
            assert environment.get("RAVEN_STREAM_ENABLED") == "false", name


# --- Capacity plan 2026-11-09 (phases 2 and 3.4) ---------------------------

_SYNTHETIC_URL = "mysql+pymysql://synthetic:synthetic@mariadb-rag:3306/synthetic"


def _rendered(service: str) -> dict[str, str]:
    values = _example_values()
    return {name: _render(value, values) for name, value in _environment(service).items()}


def test_the_dispatcher_environment_runs_300_answers_with_its_own_pool_and_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _rendered("dispatcher")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    runtime = raven_job_service.RavenJobRuntimeSettings.from_environment()
    # Measured 2026-11-10: 96 in flight is the throughput peak on 3 L40S.
    assert (runtime.concurrency, runtime.global_queue_limit, runtime.owner_queue_limit) == (96, 4000, 8)
    capacity = runtime.capacity
    assert (capacity.delivery_concurrency, capacity.retrieval_threads, capacity.raven_threads) == (8, 320, 10)
    assert (capacity.gpu_gate_cache_seconds, capacity.accept_lock_wait_seconds) == (5.0, 30.0)
    database = DatabaseSettings.from_environment(
        {**environment, "DATABASE_URL": _SYNTHETIC_URL}, env_file=_ROOT / "missing.env",
    )
    assert (database.pool_size, database.max_overflow) == (20, 20)
    assert capacity.database_threads(pool_size=database.pool_size, max_overflow=database.max_overflow) == 40
    assert environment["RAVEN_CHAT_MAX_INFLIGHT"] == "96"
    assert raven_job_service._library_gateway_max_connections() == 320
    assert raven_job_service._library_rerank_timeout_seconds() == 20.0
    # Every thread counts against the container's pids_limit.
    threads = capacity.retrieval_threads + capacity.raven_threads + 40
    assert int(_SERVICES["dispatcher"]["pids_limit"]) > threads


def test_the_api_threads_equal_its_pool_and_mariadb_admits_every_pool_with_margin() -> None:
    from scr.shared.thread_budget import ApiThreadSettings

    api = _rendered("api")
    api_database = DatabaseSettings.from_environment({**api, "DATABASE_URL": _SYNTHETIC_URL}, env_file=_ROOT / "missing.env")
    assert ApiThreadSettings.from_environment(api).threads == api_database.pool_size + api_database.max_overflow == 40
    pools = 0
    for service in ("api", "raven-inbox", "dispatcher", "library-worker"):
        settings = DatabaseSettings.from_environment(
            {**_rendered(service), "DATABASE_URL": _SYNTHETIC_URL}, env_file=_ROOT / "missing.env",
        )
        pools += settings.pool_size + settings.max_overflow
    migrate = DatabaseSettings.from_environment(
        {**_rendered("migrate"), "DATABASE_URL": _SYNTHETIC_URL}, env_file=_ROOT / "missing.env",
    )
    pools += migrate.pool_size + migrate.max_overflow
    (flag,) = [item for item in _SERVICES["mariadb-rag"]["command"] if item.startswith("--max-connections=")]
    max_connections = int(_render(flag.partition("=")[2], _example_values()))
    assert pools == 111 and max_connections >= pools + 50


def test_redis_keeps_room_above_its_own_maxmemory() -> None:
    command = _SERVICES["redis"]["command"]
    maxmemory = _render(command[command.index("--maxmemory") + 1], _example_values())
    assert maxmemory == "512mb" and command[command.index("--maxmemory-policy") + 1] == "noeviction"
    assert _render(str(_SERVICES["redis"]["mem_limit"]), _example_values()) == "640m"


def test_the_gateway_admits_the_capacity_300_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    from scr.gpu_modal.gateway.config import plan_admission

    for name, value in _rendered("gateway").items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GATEWAY_API_KEYS", "g" * 48)
    monkeypatch.setenv("MODAL_PROXY_TOKEN", "synthetic-proxy-token")
    # One co-resident Modal service: every route shares one upstream.
    for name in ("MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL", "HYBRID_BGE_SERVER_URL"):
        monkeypatch.setenv(name, "https://synthetic.invalid")
    settings = GatewaySettings.from_env()
    (pool,) = plan_admission(settings).pools
    assert (pool.capacity, pool.interactive_reserve) == (400, 100)
    assert dict(pool.route_ceilings)["chat"] == 320
    assert (settings.pool_queue_max_waiters, settings.pool_queue_wait_seconds) == (400, 60.0)
    assert (settings.rate_limit_requests_per_minute, settings.upstream_max_connections) == (6000, 400)


def test_the_inbox_handles_eight_students_at_once() -> None:
    from scr.integrations.frappe_rest.settings import RavenInboxSettings

    assert RavenInboxSettings.from_environment(_rendered("raven-inbox")).concurrency == 8


def test_the_dispatcher_carries_the_burst_scale_out_settings() -> None:
    """Plan 2026-11-10: the backlog-driven scale-out reaches the dispatcher, on by default."""

    from scr.integrations.gpu_scale import GpuScaleSettings

    text = (Path(__file__).resolve().parents[3] / "infrastructure/production/compose.yml").read_text(encoding="utf-8")
    for name in (
        "RAVEN_GPU_SCALE_ENABLED", "RAVEN_GPU_SCALE_MAX_CONTAINERS", "RAVEN_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND",
        "RAVEN_GPU_SCALE_COLD_START_SECONDS", "RAVEN_GPU_SCALE_MARGIN_SECONDS", "RAVEN_GPU_SCALE_HINT_TTL_SECONDS",
        "RAVEN_GPU_SCALE_TICK_SECONDS", "RAG_LOG_DETAIL",
    ):
        assert f"  {name}: ${{" in text, name
    defaults = GpuScaleSettings.from_environment({
        "RAVEN_GPU_SCALE_ENABLED": "true", "RAVEN_GPU_SCALE_MAX_CONTAINERS": "4",
        "RAVEN_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND": "5", "RAVEN_GPU_SCALE_COLD_START_SECONDS": "180",
        "RAVEN_GPU_SCALE_MARGIN_SECONDS": "60",
    })
    assert defaults.drain_seconds == 240
