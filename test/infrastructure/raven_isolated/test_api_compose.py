"""Render the isolated Compose defaults through the code's own validators.

``RAVEN_CHAT_MAX_NEW_TOKENS`` once defaulted to 2000 here while
``RavenChatServiceSettings.validate`` accepts only ``1..MAX_ANSWER_TOKENS``
(512), so a stack started with the defaults refused to boot.  These tests read
the Compose files, substitute every ``${NAME:-default}`` with its default (and
a synthetic placeholder for each ``${NAME:?...}`` the operator must supply),
then run the very settings classes the containers run at startup.  A default
the code rejects fails here instead of at ``docker compose up``.

Nothing here reads a runtime env file, opens a socket or imports a module that
dispatches a paid call.
"""
from __future__ import annotations

from pathlib import Path
import re

import pytest
import yaml

from scr.DB.config import DatabaseSettings
from scr.integrations.lms_reader import LmsReaderSettings
from scr.integrations.raven_chat_service import RavenChatServiceSettings
from scr.integrations.raven_job_service import RavenJobRuntimeSettings
from scr.integrations.streaming.contracts import RavenStreamSettings
from scr.prompt_budget import MAX_ANSWER_TOKENS
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.library.worker import LibraryWorkerRuntimeSettings
from scr.stores.library.lms_sync import LmsSyncSettings


_ISOLATED = Path(__file__).parents[3] / "infrastructure" / "raven_isolated"
_API_COMPOSE = _ISOLATED / "api.compose.yml"
_EVALUATION_COMPOSE = _ISOLATED / "evaluation.compose.yml"

_SUBSTITUTION = re.compile(r"\$\{(?P<name>[A-Z0-9_]+)(?:(?P<op>:-|:\?)(?P<arg>[^}]*))?\}")

# Synthetic stand-ins for the values Compose refuses to default.  None is a
# real credential; each only has the shape the validator demands.
_REQUIRED_PLACEHOLDERS = {
    "RAVEN_ISOLATED_DATABASE_URL": "mysql+pymysql://synthetic:synthetic@mariadb:3306/synthetic_site",
    "RAVEN_ISOLATED_CHAT_SERVICE_TOKEN": "s" * 48,
    "RAVEN_ISOLATED_BRIDGE_CALLBACK_TOKEN": "c" * 48,
    "RAVEN_ISOLATED_STREAM_TOKEN": "t" * 48,
    "RAVEN_ISOLATED_GATEWAY_API_KEY": "g" * 48,
    "RAVEN_ISOLATED_LIBRARY_QDRANT_URL": "http://raven-library-qdrant:6333",
}


def _render(value: object) -> str:
    """Resolve Compose interpolation exactly as an unset operator variable would."""

    def substitute(match: re.Match[str]) -> str:
        name, operator, argument = match.group("name"), match.group("op"), match.group("arg")
        if operator == ":-":
            return argument
        if operator == ":?":
            assert name in _REQUIRED_PLACEHOLDERS, f"add a synthetic placeholder for required {name}"
            return _REQUIRED_PLACEHOLDERS[name]
        raise AssertionError(f"{name} has no default; an unset value would render empty")

    return _SUBSTITUTION.sub(substitute, str(value))


def _rendered_environment(environment: dict[str, object]) -> dict[str, str]:
    return {name: _render(value) for name, value in environment.items()}


def _apply(monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]) -> None:
    # Start from a clean slate for every variable a validator below reads, so a
    # developer's shell cannot make a broken default pass.
    for name in (
        "RAVEN_EVALUATION_BUDGET_V2_ENABLED",
        "RAVEN_CHAT_GATEWAY_KEY_ID",
        "RAVEN_CHAT_AUXILIARY_GATEWAY_KEY_ID",
        "RAVEN_SERVICE_AUTH_MODE",
        "RAG_RUN_MODE",
        "RAVEN_LIBRARY_INGEST_EMBEDDING_MIN_INTERVAL_SECONDS",
        "RAVEN_LIBRARY_ALLOWED_JOB_IDS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)


def _api_payload() -> dict:
    return yaml.safe_load(_API_COMPOSE.read_text(encoding="utf-8"))


def test_the_native_runtime_defaults_pass_every_startup_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    environment = _rendered_environment(_api_payload()["x-native-runtime"])
    _apply(monkeypatch, environment)

    chat = RavenChatServiceSettings.from_environment()
    jobs = RavenJobRuntimeSettings.from_environment()
    # The dispatcher's own cross-check (raven_job_service.run_native_dispatcher_from_environment).
    assert jobs.generation_lease_seconds > chat.request_timeout_seconds + 5
    DatabaseSettings.from_environment(environment, env_file="/nonexistent/.env")
    RavenStreamSettings.from_environment()


def test_the_max_new_tokens_default_is_the_code_default_and_within_the_answer_reservation() -> None:
    rendered = _render(_api_payload()["x-native-runtime"]["RAVEN_CHAT_MAX_NEW_TOKENS"])
    assert int(rendered) == RavenChatServiceSettings.max_new_tokens == MAX_ANSWER_TOKENS


def test_the_library_worker_defaults_pass_its_startup_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _api_payload()
    worker = payload["services"]["raven-library-worker"]["environment"]
    environment = _rendered_environment({**payload["x-native-runtime"], **{k: v for k, v in worker.items() if k != "<<"}})
    _apply(monkeypatch, environment)
    LibraryWorkerRuntimeSettings.from_environment()


def test_the_evaluation_runner_defaults_pass_the_chat_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = yaml.safe_load(_EVALUATION_COMPOSE.read_text(encoding="utf-8"))
    runner = payload["services"]["raven-library-evaluation"]["environment"]
    _apply(monkeypatch, _rendered_environment(runner))
    RavenChatServiceSettings.from_environment()


@pytest.mark.parametrize("compose_file", sorted(_ISOLATED.glob("*.yml")), ids=lambda path: path.name)
def test_no_isolated_compose_file_renders_an_answer_budget_the_api_refuses(compose_file: Path) -> None:
    text = compose_file.read_text(encoding="utf-8")
    for match in re.finditer(r"^\s*RAVEN_CHAT_MAX_NEW_TOKENS:\s*(?P<value>.+?)\s*$", text, re.MULTILINE):
        rendered = _render(match.group("value").strip().strip('"'))
        assert 1 <= int(rendered) <= MAX_ANSWER_TOKENS, (compose_file.name, rendered)


def test_the_serving_ledger_is_wired_only_through_an_optional_gitignored_env_file() -> None:
    services = _api_payload()["services"]
    for name in ("raven-isolated-api", "rag-chat-native-dispatcher"):
        service = services[name]
        # M8.1 added the optional LangSmith file beside it; the ledger file is unchanged.
        assert service["env_file"] == [
            {"path": ".serving-ledger.runtime.env", "required": False},
            {"path": ".langsmith.runtime.env", "required": False},
        ]
        assert "../../.cache/serving-ledger:/run/raven-serving-ledger" in service["volumes"]
        # The path never appears as a literal environment value, so the guard
        # stays unconfigured -- unmetered since M4.12 (2026-10-12), enforcing
        # and failing closed only once the operator writes the file.
        assert "RAVEN_MODEL_COST_LEDGER_PATH" not in service["environment"]
    for name in ("raven-isolated-gateway", "raven-library-worker", "raven-isolated-migrate"):
        assert ".serving-ledger.runtime.env" not in str(services[name].get("env_file", ""))


def test_the_gateway_healthcheck_is_local_and_shallow_and_never_probes_modal() -> None:
    """Docker polls the gateway every 10 s; that poll must not wake a scale-to-zero Modal app.

    ``/healthz`` answers from the gateway process alone.  ``/readyz`` would be
    shallow too at the code default, but the healthcheck must not depend on
    an env file nobody here may read, so it never names ``/readyz`` at all.
    """

    gateway = _api_payload()["services"]["raven-isolated-gateway"]
    test = gateway["healthcheck"]["test"]
    rendered = " ".join(str(part) for part in test)
    assert "http://127.0.0.1:8000/healthz" in rendered
    assert "/readyz" not in rendered and "probe" not in rendered
    # No isolated compose file turns plain /readyz into an upstream probe.
    for compose_file in sorted(_ISOLATED.glob("*.compose.yml")) + [_ISOLATED / "compose.yml"]:
        text = compose_file.read_text(encoding="utf-8")
        assert "GATEWAY_READYZ_PROBE_UPSTREAMS" not in text, compose_file.name


_LIBRARY_ACTIVATE = _ISOLATED / "library.activate.compose.yml"
_LANGSMITH_NAMES = (
    "LANGSMITH_API_KEY", "LANGSMITH_ENDPOINT", "LANGSMITH_PROJECT", "RAG_TRACE_EXPORT_ENABLED",
    "RAG_TRACE_REDACTION_MODE", "RAG_TRACE_CLOUD_FULL_TEXT", "RAG_TRACE_PSEUDONYM_KEY_FILE", "RAG_TRACE_ENDPOINT",
)


def test_langsmith_is_wired_only_through_an_optional_gitignored_env_file() -> None:
    """M8.1: api, dispatcher and worker read one operator-written file; Compose holds no value."""

    langsmith = {"path": ".langsmith.runtime.env", "required": False}
    services = _api_payload()["services"]
    for name in ("raven-isolated-api", "rag-chat-native-dispatcher", "raven-library-worker"):
        assert langsmith in services[name]["env_file"], name
    activation = yaml.safe_load(_LIBRARY_ACTIVATE.read_text(encoding="utf-8"))["services"]
    assert activation["raven-library-worker"]["env_file"] == [langsmith]
    for name in ("raven-isolated-gateway", "raven-isolated-migrate"):
        assert ".langsmith.runtime.env" not in str(services[name].get("env_file", ""))
    # No literal tracing value anywhere: tracing stays off unless the operator writes the file.
    for text in (_API_COMPOSE.read_text(encoding="utf-8"), _LIBRARY_ACTIVATE.read_text(encoding="utf-8")):
        for name in _LANGSMITH_NAMES:
            assert f"{name}:" not in text and f"{name}=" not in text, name
    # The trace pseudonym key directory is mounted read-only where it is read.
    key_mount = "../../.cache/langsmith:/run/raven-langsmith:ro"
    assert key_mount in services["rag-chat-native-dispatcher"]["volumes"]
    assert key_mount in services["raven-library-worker"]["volumes"]
    assert key_mount in activation["raven-library-worker"]["volumes"]
    assert key_mount not in services["raven-isolated-api"].get("volumes", [])


def test_the_langsmith_env_file_is_gitignored() -> None:
    gitignore = (_ISOLATED.parents[1] / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "*.runtime.env" in gitignore


def test_the_library_worker_runs_the_lms_capable_mode_and_shares_the_switch_with_the_api() -> None:
    """M13 T12: the worker entrypoint that can run lms_sync, gated by one variable both services read."""

    payload = _api_payload()
    worker = payload["services"]["raven-library-worker"]
    assert worker["command"] == ["python", "-m", "scr.integrations.lms_sync_app"]
    runtime = payload["x-native-runtime"]
    assert payload["services"]["raven-isolated-api"]["environment"] == runtime
    assert runtime["RAVEN_LMS_SYNC_ENABLED"] == "${RAVEN_ISOLATED_LMS_SYNC_ENABLED:-false}"
    settings = LmsSyncSettings.from_environment(_rendered_environment(runtime))
    assert settings == LmsSyncSettings(enabled=False, interval_seconds=3600)
    assert "RAVEN_LMS_SYNC_PRINCIPAL" in worker["environment"]


def test_the_api_reads_the_same_lms_sync_principal_as_the_worker() -> None:
    """The notify route compares a notice's owner claim with the principal the worker signs with."""

    payload = _api_payload()
    runtime = payload["x-native-runtime"]
    assert runtime["RAVEN_LMS_SYNC_PRINCIPAL"] == "${RAVEN_ISOLATED_LMS_SYNC_PRINCIPAL:-}"
    for service in ("raven-isolated-api", "raven-library-worker"):
        environment = payload["services"][service]["environment"]
        assert environment["RAVEN_LMS_SYNC_PRINCIPAL"] == runtime["RAVEN_LMS_SYNC_PRINCIPAL"], service
    activation = yaml.safe_load(_LIBRARY_ACTIVATE.read_text(encoding="utf-8"))["services"]
    for service in ("raven-isolated-api", "raven-library-worker"):
        # No overlay may give one side a different switch or principal.
        overrides = activation[service].get("environment", {})
        assert not {name for name in overrides if name.startswith("RAVEN_LMS_SYNC_")}, service


def test_the_opted_in_isolated_worker_builds_the_lms_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """T17: with the switch on and a principal set, the activated worker composes the signed reader."""

    worker = _api_payload()["services"]["raven-library-worker"]["environment"]
    activated = yaml.safe_load(_LIBRARY_ACTIVATE.read_text(encoding="utf-8"))["services"]["raven-library-worker"]
    environment = _rendered_environment({**worker, **activated["environment"]})
    environment["RAVEN_LMS_SYNC_ENABLED"] = "true"
    environment["RAVEN_LMS_SYNC_PRINCIPAL"] = "rag-lms-sync@service.invalid"
    # WS4: the bridge callback token is optional in Compose now (rest is the
    # default); this bridge-mode LMS reader needs one, as the operator sets it.
    environment["RAVEN_BRIDGE_CALLBACK_TOKEN"] = _REQUIRED_PLACEHOLDERS["RAVEN_ISOLATED_BRIDGE_CALLBACK_TOKEN"]
    assert LmsSyncSettings.from_environment(environment).enabled
    _apply(monkeypatch, environment)
    auth = ServiceAuthSettings(
        mode=environment["RAVEN_SERVICE_AUTH_MODE"],
        environment=environment["RAVEN_SERVICE_AUTH_ENVIRONMENT"],
        authority=environment["RAVEN_SERVICE_AUTH_AUTHORITY"],
        # Synthetic stand-in for the keyring file; not a real credential.
        keys=(ServiceKey("isolated-native-read-test", ServicePurpose.NATIVE_READ, environment["RAVEN_CHAT_SITE"], b"r" * 32),),
        replay_redis_url=environment["RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL"],
        allow_insecure_same_host_http=environment["RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP"] == "true",
    )
    settings = LmsReaderSettings.from_environment(service_auth_settings=auth)
    assert settings.catalog_url == "http://raven-bridge:8000/api/method/raven_chat_bridge.lms_read.lms_catalog"
    assert settings.bridge_host == "raven.localhost"
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", "")
    with pytest.raises(RuntimeError, match="RAVEN_LMS_SYNC_PRINCIPAL must be"):
        LmsReaderSettings.from_environment(service_auth_settings=auth)


def test_the_isolated_api_keeps_manual_uploads_open_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """M13 (2026-10-13): production closes manual uploads; the local stack keeps them open for trials and tests."""

    from scr.shared.env_flags import library_manual_upload_enabled_from_environment

    activation = yaml.safe_load(_LIBRARY_ACTIVATE.read_text(encoding="utf-8"))["services"]
    api = activation["raven-isolated-api"]["environment"]
    assert api["RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"] == "${RAVEN_ISOLATED_LIBRARY_MANUAL_UPLOAD_ENABLED:-true}"
    for service, definition in activation.items():
        # WS4: the inbox runs the API's own composition, so it shares the
        # API's library environment (it serves no upload route).
        if service not in {"raven-isolated-api", "raven-inbox"}:
            assert "RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED" not in (definition.get("environment") or {}), service
    rendered = _rendered_environment({"RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED": api["RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"]})
    monkeypatch.setenv("RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED", rendered["RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED"])
    assert library_manual_upload_enabled_from_environment() is True


# ---------------------------------------------------------------------------
# WS4 (2026-10-29): rest integration by default, legacy surfaces behind flags
# ---------------------------------------------------------------------------

_AUTH_ACTIVATE = _ISOLATED / "auth.activate.compose.yml"
_FRAPPE_REST_KEY_MOUNT = "../../.cache/frappe-rest:/run/frappe-rest:ro"


def test_the_runtime_defaults_select_rest_and_keep_every_legacy_surface_off() -> None:
    from scr.integrations.frappe_rest.settings import RavenIntegrationSettings
    from scr.main import ApiSurfaceSettings

    environment = _rendered_environment(_api_payload()["x-native-runtime"])
    assert RavenIntegrationSettings.from_environment(environment).mode == "rest"
    assert ApiSurfaceSettings.from_environment(environment) == ApiSurfaceSettings(
        legacy_bridge_routes_enabled=False, raven_stream_enabled=False
    )


def test_the_frappe_rest_defaults_pass_the_settings_validator_once_the_operator_names_the_assistant() -> None:
    from scr.integrations.frappe_rest.settings import FrappeRestSettings, FrappeRestSettingsError

    environment = _rendered_environment(_api_payload()["x-native-runtime"])
    # The assistant account is the operator's to create: empty refuses startup.
    assert environment["FRAPPE_REST_ASSISTANT_USER"] == ""
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_ASSISTANT_USER is required in rest mode"):
        FrappeRestSettings.from_environment(environment)
    settings = FrappeRestSettings.from_environment({**environment, "FRAPPE_REST_ASSISTANT_USER": "assistant@raven.localhost"})
    assert settings.base_url == "http://raven.localhost:8000"
    assert str(settings.assistant_key_file) == "/run/frappe-rest/assistant.key"
    assert str(settings.service_key_file) == "/run/frappe-rest/service.key"


def test_no_frappe_rest_credential_is_a_compose_value() -> None:
    """Credentials are files; Compose names their paths and nothing else."""

    runtime = _api_payload()["x-native-runtime"]
    for name, value in runtime.items():
        if name.startswith("FRAPPE_REST_") and ("KEY" in name or "SECRET" in name or "TOKEN" in name):
            assert name.endswith("_KEY_FILE") and str(value).startswith("/run/frappe-rest/"), name
    for compose_file in (_API_COMPOSE, _LIBRARY_ACTIVATE, _AUTH_ACTIVATE):
        text = compose_file.read_text(encoding="utf-8")
        assert re.findall(r"^\s*(FRAPPE_REST_\w*(?:KEY|SECRET|TOKEN)\w*):", text, re.MULTILINE) in (
            [],
            ["FRAPPE_REST_ASSISTANT_KEY_FILE", "FRAPPE_REST_SERVICE_KEY_FILE"],
        ), compose_file.name


def test_the_bridge_settings_are_optional_now_that_rest_is_the_default() -> None:
    runtime = _api_payload()["x-native-runtime"]
    # Read only in legacy_bridge mode, so Compose no longer demands them.
    for name in ("RAVEN_BRIDGE_CALLBACK_URL", "RAVEN_BRIDGE_CALLBACK_TOKEN", "RAVEN_STREAM_SERVICE_TOKEN"):
        assert ":?" not in str(runtime[name]), name
    assert "raven-bridge:8000" in _render(runtime["RAVEN_BRIDGE_CALLBACK_URL"])


def test_the_raven_inbox_is_an_optional_profile_with_the_api_environment() -> None:
    services = _api_payload()["services"]
    inbox = services["raven-inbox"]
    assert inbox["profiles"] == ["raven-inbox"]
    assert inbox["command"] == ["python", "-m", "scr.raven_inbox"]
    assert inbox["environment"] == _api_payload()["x-native-runtime"]
    assert inbox["volumes"] == [_FRAPPE_REST_KEY_MOUNT]
    # The services that call Frappe in rest mode read the key files read-only.
    for name in ("raven-isolated-api", "rag-chat-native-dispatcher"):
        assert _FRAPPE_REST_KEY_MOUNT in services[name]["volumes"], name
    for name in ("raven-isolated-gateway", "raven-isolated-migrate"):
        assert _FRAPPE_REST_KEY_MOUNT not in services[name].get("volumes", []), name
    # Overlays give the inbox exactly what they give the API.
    auth = yaml.safe_load(_AUTH_ACTIVATE.read_text(encoding="utf-8"))["services"]
    assert auth["raven-inbox"]["environment"] == auth["raven-isolated-api"]["environment"]
    assert auth["raven-inbox"]["volumes"] == auth["raven-isolated-api"]["volumes"]
    library = yaml.safe_load(_LIBRARY_ACTIVATE.read_text(encoding="utf-8"))["services"]
    for key in ("environment", "volumes", "depends_on"):
        assert library["raven-inbox"][key] == library["raven-isolated-api"][key], key
