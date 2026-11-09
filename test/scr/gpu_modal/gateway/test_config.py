from __future__ import annotations

import pytest

from scr.gpu_modal.gateway.config import GatewaySettings, MAX_CHAT_IMAGE_REQUEST_BYTES
from scr.shared.service_auth import MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES


def _gateway_environment(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = {
        "GATEWAY_API_KEY": "a" * 32,
        "GATEWAY_API_KEYS": "",
        "MODAL_PROXY_TOKEN": "modal-proxy-token",
        "MEDMO_SERVER_URL": "https://medmo.example.invalid",
        "BGE_SERVER_URL": "https://embedding.example.invalid",
        "RERANKER_SERVER_URL": "https://reranker.example.invalid",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_gateway_rejects_non_finite_timeout_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _gateway_environment(monkeypatch, GATEWAY_REQUEST_TIMEOUT_SECONDS=value)

    with pytest.raises(ValueError, match="GATEWAY_REQUEST_TIMEOUT_SECONDS"):
        GatewaySettings.from_env()


def test_gateway_keyring_is_bounded_ascii_unique_and_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = "a" * 32, "b" * 32
    _gateway_environment(monkeypatch, GATEWAY_API_KEYS=f"{first},{second}")

    settings = GatewaySettings.from_env()

    assert settings.api_keys == (first, second)
    assert first not in repr(settings)
    assert "modal-proxy-token" not in repr(settings)


@pytest.mark.parametrize(
    "keyring",
    ["short", ",".join(chr(65 + index) * 32 for index in range(5)), ",".join(["a" * 32, "a" * 32])],
)
def test_gateway_rejects_invalid_or_unbounded_keyring(monkeypatch: pytest.MonkeyPatch, keyring: str) -> None:
    _gateway_environment(monkeypatch, GATEWAY_API_KEYS=keyring)

    with pytest.raises(ValueError, match="Gateway API keys"):
        GatewaySettings.from_env()


def test_signed_gateway_requires_an_explicit_site_and_production_cannot_fall_back_to_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gateway_environment(monkeypatch, GATEWAY_SERVICE_AUTH_MODE="signed", GATEWAY_ENVIRONMENT="isolated")
    with pytest.raises(ValueError, match="GATEWAY_SERVICE_AUTH_SITE"):
        GatewaySettings.from_env()

    _gateway_environment(monkeypatch, GATEWAY_SERVICE_AUTH_MODE="development", GATEWAY_ENVIRONMENT="production")
    with pytest.raises(ValueError, match="limited to development"):
        GatewaySettings.from_env()


def test_gateway_allows_only_a_bounded_larger_chat_image_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(monkeypatch, GATEWAY_MAX_REQUEST_BYTES="100", GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES="120")

    settings = GatewaySettings.from_env()

    assert settings.request_body_limit(method="POST", path="/v1/chat/completions") == 120
    assert settings.request_body_limit(method="POST", path="/v1/embeddings") == 100


def test_gateway_image_transport_cap_matches_the_scoped_signed_envelope() -> None:
    assert MAX_CHAT_IMAGE_REQUEST_BYTES == MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES


def test_gateway_rejects_chat_image_envelope_smaller_than_general_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(monkeypatch, GATEWAY_MAX_REQUEST_BYTES="120", GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES="100")

    with pytest.raises(ValueError, match="GATEWAY_MAX_CHAT_IMAGE_REQUEST_BYTES"):
        GatewaySettings.from_env()


def test_gateway_hybrid_url_is_optional_but_validated_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(monkeypatch)
    assert GatewaySettings.from_env().hybrid_embedding_url == ""

    _gateway_environment(monkeypatch, HYBRID_BGE_SERVER_URL="http://hybrid.example.invalid")
    with pytest.raises(ValueError, match="HYBRID_BGE_SERVER_URL"):
        GatewaySettings.from_env()


def test_gateway_readiness_path_defaults_to_model_readiness_and_allows_only_the_two_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The co-resident service's /health proves process liveness only; /readyz proves the models."""
    _gateway_environment(monkeypatch)
    assert GatewaySettings.from_env().medmo_readiness_path == "/readyz"
    assert GatewaySettings(
        api_key="a" * 32, modal_proxy_token="t", medmo_url="https://m.invalid",
        embedding_url="https://e.invalid", reranker_url="https://r.invalid",
    ).medmo_readiness_path == "/readyz"

    _gateway_environment(monkeypatch, GATEWAY_MEDMO_READINESS_PATH="/health")
    assert GatewaySettings.from_env().medmo_readiness_path == "/health"

    _gateway_environment(monkeypatch, GATEWAY_MEDMO_READINESS_PATH="/v1/chat/completions")
    with pytest.raises(ValueError, match="GATEWAY_MEDMO_READINESS_PATH"):
        GatewaySettings.from_env()


# --- mirrored strict booleans: parsed, never imported ----------------------------

import ast  # noqa: E402
from pathlib import Path  # noqa: E402

from scr.gpu_modal.gateway import config as gateway_config  # noqa: E402

ENV_FLAGS_SOURCE = Path(__file__).resolve().parents[4] / "scr" / "shared" / "env_flags.py"


def _frozenset_assignments(path: Path) -> dict[str, frozenset[str]]:
    found: dict[str, frozenset[str]] = {}
    for node in ast.parse(path.read_text()).body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id != "frozenset" or not call.args:
            continue
        argument = call.args[0]
        if not isinstance(argument, ast.Set) or not all(
            isinstance(element, ast.Constant) and isinstance(element.value, str) for element in argument.elts
        ):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                found[target.id] = frozenset(element.value for element in argument.elts)  # type: ignore[union-attr]
    return found


def test_the_gateway_strict_boolean_mirror_is_exactly_the_shared_seam() -> None:
    """``scr/shared/env_flags.py`` cannot be imported here (gpu_service_boundary)."""
    shared = _frozenset_assignments(ENV_FLAGS_SOURCE)
    assert shared["TRUE_VALUES"] == gateway_config.STRICT_TRUE_VALUES == frozenset({"true"})
    assert shared["FALSE_VALUES"] == gateway_config.STRICT_FALSE_VALUES == frozenset({"false"})


def test_the_gateway_config_imports_nothing_from_the_monolith() -> None:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(Path(gateway_config.__file__).read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
    assert not {name for name in imported if name.startswith("scr")}


def test_readyz_upstream_probing_is_off_unless_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(monkeypatch)
    monkeypatch.delenv("GATEWAY_READYZ_PROBE_UPSTREAMS", raising=False)
    assert GatewaySettings.from_env().readyz_probe_upstreams is False
    _gateway_environment(monkeypatch, GATEWAY_READYZ_PROBE_UPSTREAMS="true")
    assert GatewaySettings.from_env().readyz_probe_upstreams is True


@pytest.mark.parametrize("spelling", ["1", "0", "yes", "no", "on", "off", "TRUE!"])
def test_readyz_probe_flag_rejects_tolerant_spellings(monkeypatch: pytest.MonkeyPatch, spelling: str) -> None:
    _gateway_environment(monkeypatch, GATEWAY_READYZ_PROBE_UPSTREAMS=spelling)
    with pytest.raises(ValueError, match="exactly 'true' or 'false'"):
        GatewaySettings.from_env()


def test_pool_priority_breaker_and_replica_settings_parse_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(
        monkeypatch,
        BGE_SERVER_URL="https://medmo.example.invalid",
        RERANKER_SERVER_URL="https://medmo.example.invalid",
        GATEWAY_REPLICAS="2",
        GATEWAY_POOL_MAX_INFLIGHT="12",
        GATEWAY_POOL_INTERACTIVE_RESERVE="6",
        GATEWAY_POOL_OVERRIDES="rerank+chat+embedding=16/8",
        GATEWAY_BREAKER_FAILURE_THRESHOLD="3",
        GATEWAY_READYZ_PROBE_UPSTREAMS=" FALSE ",
        GATEWAY_BATCH_RETRY_AFTER_SECONDS="9",
    )
    settings = GatewaySettings.from_env()
    assert settings.pool_overrides == (("chat+embedding+rerank", 16, 8),)
    assert settings.readyz_probe_upstreams is False
    assert (settings.replicas, settings.breaker_failure_threshold, settings.batch_retry_after_seconds) == (2, 3, 9)
    (pool,) = gateway_config.plan_admission(settings).pools
    assert (pool.capacity, pool.interactive_reserve, pool.batch_ceiling) == (8, 4, 4)
    assert "medmo.example.invalid" not in repr(settings)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("GATEWAY_POOL_OVERRIDES", "chat=8", "label=capacity/reserve"),
        ("GATEWAY_POOL_OVERRIDES", "gpu=8/2", "route names"),
        ("GATEWAY_POOL_OVERRIDES", "chat+chat=8/2", "route names"),
        ("GATEWAY_POOL_OVERRIDES", "chat+embedding=8/2", "do not form"),
        ("GATEWAY_FALLBACK_POLICY", "cached_answer", "no answer cache exists"),
        ("GATEWAY_FALLBACK_POLICY", "smaller_model", "no second, smaller model"),
        ("GATEWAY_FALLBACK_POLICY", "external_api", "no external model API"),
        ("GATEWAY_POOL_QUEUE_WAIT_SECONDS", "121", "at most 120"),
        ("GATEWAY_UPSTREAM_MAX_CONNECTIONS", "0", "GATEWAY_UPSTREAM_MAX_CONNECTIONS"),
        ("GATEWAY_UPSTREAM_MAX_CONNECTIONS", "4097", "GATEWAY_UPSTREAM_MAX_CONNECTIONS"),
        ("GATEWAY_UPSTREAM_MAX_CONNECTIONS", "many", "GATEWAY_UPSTREAM_MAX_CONNECTIONS"),
        ("GATEWAY_RETRIEVAL_READINESS_PATH", "/live", "GATEWAY_RETRIEVAL_READINESS_PATH"),
        ("GATEWAY_REPLICAS", "0", "GATEWAY_REPLICAS"),
        ("GATEWAY_READYZ_PROBE_TIMEOUT_SECONDS", "31", "GATEWAY_READYZ_PROBE_TIMEOUT_SECONDS"),
        ("GATEWAY_BREAKER_OPEN_SECONDS", "601", "GATEWAY_BREAKER_OPEN_SECONDS"),
    ],
)
def test_unsafe_admission_settings_refuse_startup(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, message: str,
) -> None:
    _gateway_environment(monkeypatch, **{name: value})
    with pytest.raises(ValueError, match=message):
        GatewaySettings.from_env()


def test_queue_wait_must_fit_inside_the_aligned_request_window(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(
        monkeypatch, GATEWAY_REQUEST_TIMEOUT_SECONDS="12", GATEWAY_CONNECT_TIMEOUT_SECONDS="10",
        GATEWAY_POOL_QUEUE_WAIT_SECONDS="2",
    )
    with pytest.raises(ValueError, match="fit inside GATEWAY_REQUEST_TIMEOUT_SECONDS"):
        GatewaySettings.from_env()
    # The deployed 600 s query window with the defaults is coherent.
    _gateway_environment(monkeypatch, GATEWAY_REQUEST_TIMEOUT_SECONDS="600", GATEWAY_POOL_QUEUE_WAIT_SECONDS="0.05")
    assert GatewaySettings.from_env().request_timeout_seconds == 600


def test_the_cold_start_retry_is_short_by_default_so_the_durable_queue_does_the_long_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-11-01: the gateway answers not_ready fast; the dispatcher's job table waits up to 8 minutes."""
    _gateway_environment(monkeypatch)
    monkeypatch.delenv("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", raising=False)
    monkeypatch.delenv("GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS", raising=False)
    settings = GatewaySettings.from_env()
    assert settings.cold_start_retry_budget_seconds == gateway_config.DEFAULT_COLD_START_RETRY_BUDGET_SECONDS == 20.0
    assert settings.cold_start_retry_max_attempts == gateway_config.DEFAULT_COLD_START_RETRY_MAX_ATTEMPTS == 8
    # The dataclass default and the environment default are the same number.
    field_defaults = {name: field.default for name, field in GatewaySettings.__dataclass_fields__.items()}
    assert field_defaults["cold_start_retry_budget_seconds"] == 20.0
    assert field_defaults["cold_start_retry_max_attempts"] == 8
    # Never again the old 300 s: that number now means only Modal's scaledown_window.
    assert settings.cold_start_retry_budget_seconds < 300


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", "301", "GATEWAY_COLD_START_RETRY_BUDGET_SECONDS"),
        ("GATEWAY_COLD_START_RETRY_BUDGET_SECONDS", "0", "GATEWAY_COLD_START_RETRY_BUDGET_SECONDS"),
        ("GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS", "65", "GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS"),
    ],
)
def test_a_long_or_empty_cold_start_retry_refuses_startup(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, message: str,
) -> None:
    _gateway_environment(monkeypatch, **{name: value})
    with pytest.raises(ValueError, match=message):
        GatewaySettings.from_env()


def test_the_cold_start_retry_must_end_before_the_request_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(
        monkeypatch, GATEWAY_COLD_START_RETRY_BUDGET_SECONDS="30", GATEWAY_REQUEST_TIMEOUT_SECONDS="30",
        GATEWAY_POOL_QUEUE_WAIT_SECONDS="0.05", GATEWAY_CONNECT_TIMEOUT_SECONDS="5",
    )
    with pytest.raises(ValueError, match="below GATEWAY_REQUEST_TIMEOUT_SECONDS"):
        GatewaySettings.from_env()
    _gateway_environment(monkeypatch, GATEWAY_COLD_START_RETRY_BUDGET_SECONDS="25", GATEWAY_REQUEST_TIMEOUT_SECONDS="30")
    assert GatewaySettings.from_env().cold_start_retry_budget_seconds == 25.0


def test_the_upstream_connection_ceiling_is_unset_by_default_and_typed_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity plan 2026-11-09: unset keeps httpx's own pool; set, it is one bounded integer."""
    _gateway_environment(monkeypatch)
    monkeypatch.delenv("GATEWAY_UPSTREAM_MAX_CONNECTIONS", raising=False)
    assert GatewaySettings.from_env().upstream_max_connections is None
    _gateway_environment(monkeypatch, GATEWAY_UPSTREAM_MAX_CONNECTIONS="400")
    assert GatewaySettings.from_env().upstream_max_connections == 400


def test_the_capacity_300_production_values_plan_one_shared_pool_that_admits_300_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The compose values for 300 questions at once (capacity plan 2026-11-09, phase 2).

    One Modal container serves chat, embedding and rerank, so the three routes
    form one pool of 400 in which each route may hold 320, a full pool waits a
    minute in a queue of 400 instead of a 503, and 3000 requests a minute
    cover about four model calls per question.
    """
    _gateway_environment(
        monkeypatch,
        MEDMO_SERVER_URL="https://query.example.invalid",
        BGE_SERVER_URL="https://query.example.invalid",
        RERANKER_SERVER_URL="https://query.example.invalid",
        GATEWAY_MAX_INFLIGHT_REQUESTS="400",
        GATEWAY_POOL_MAX_INFLIGHT="400",
        GATEWAY_POOL_INTERACTIVE_RESERVE="100",
        GATEWAY_MAX_INFLIGHT_CHAT="320",
        GATEWAY_MAX_INFLIGHT_EMBEDDING="320",
        GATEWAY_MAX_INFLIGHT_RERANK="320",
        GATEWAY_POOL_QUEUE_MAX_WAITERS="400",
        GATEWAY_POOL_QUEUE_WAIT_SECONDS="60",
        GATEWAY_RATE_LIMIT_REQUESTS_PER_MINUTE="3000",
        GATEWAY_RATE_LIMIT_INTERACTIVE_RESERVE_PER_MINUTE="750",
        GATEWAY_UPSTREAM_MAX_CONNECTIONS="400",
    )
    settings = GatewaySettings.from_env()
    plan = gateway_config.plan_admission(settings)
    (pool,) = plan.pools
    assert (pool.capacity, pool.interactive_reserve) == (400, 100)
    assert dict(pool.route_ceilings) == {"chat": 320, "embedding": 320, "rerank": 320}
    assert (plan.rate_limit_per_minute, plan.rate_limit_interactive_reserve) == (3000, 750)
    assert (settings.pool_queue_max_waiters, settings.pool_queue_wait_seconds) == (400, 60.0)
