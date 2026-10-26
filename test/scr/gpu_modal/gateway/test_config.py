from __future__ import annotations

import pytest

from scr.gpu_modal.gateway.config import MAX_CHAT_IMAGE_REQUEST_BYTES, GatewaySettings
from scr.shared.service_auth import MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES


def _gateway_environment(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    values = {
        "GATEWAY_API_KEY": "a" * 32,
        "GATEWAY_API_KEYS": "",
        "MODAL_PROXY_TOKEN": "modal-proxy-token",
        "MEDMO_SERVER_URL": "https://university--generation.modal.run",
        "BGE_SERVER_URL": "http://127.0.0.2:8080",
        "RERANKER_SERVER_URL": "http://127.0.0.3:8080",
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_gateway_rejects_non_finite_timeout_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _gateway_environment(monkeypatch, GATEWAY_REQUEST_TIMEOUT_SECONDS=value)

    with pytest.raises(ValueError, match="GATEWAY_REQUEST_TIMEOUT_SECONDS"):
        GatewaySettings.from_env()


def test_gateway_generation_sampling_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _gateway_environment(monkeypatch)
    assert (GatewaySettings.from_env().generation_temperature, GatewaySettings.from_env().generation_top_p,
            GatewaySettings.from_env().generation_top_k) == (0.0, 1.0, -1)

    _gateway_environment(monkeypatch, GATEWAY_GENERATION_TEMPERATURE="0.25", GATEWAY_GENERATION_TOP_P="0.9",
                         GATEWAY_GENERATION_TOP_K="20")
    settings = GatewaySettings.from_env()
    assert (settings.generation_temperature, settings.generation_top_p, settings.generation_top_k) == (0.25, 0.9, 20)


@pytest.mark.parametrize(
    ("name", "value"),
    [("GATEWAY_GENERATION_TEMPERATURE", "NaN"), ("GATEWAY_GENERATION_TEMPERATURE", "2.1"),
     ("GATEWAY_GENERATION_TOP_P", "0"), ("GATEWAY_GENERATION_TOP_P", "1.1"),
     ("GATEWAY_GENERATION_TOP_K", "-2"), ("GATEWAY_GENERATION_TOP_K", "1.5")],
)
def test_gateway_rejects_invalid_generation_sampling_settings(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    _gateway_environment(monkeypatch, **{name: value})
    with pytest.raises(ValueError, match=name):
        GatewaySettings.from_env()


def test_gateway_keyring_is_bounded_ascii_unique_and_not_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = "a" * 32, "b" * 32
    _gateway_environment(monkeypatch, GATEWAY_API_KEYS=f"{first},{second}")

    settings = GatewaySettings.from_env()

    assert settings.api_keys == (first, second)
    assert first not in repr(settings)
    assert "modal-proxy-token" not in repr(settings)


def test_development_still_requires_a_bearer_key(monkeypatch):
    _gateway_environment(monkeypatch, GATEWAY_API_KEY="", GATEWAY_API_KEYS="", GATEWAY_SERVICE_AUTH_MODE="development")
    with pytest.raises(ValueError, match="GATEWAY_API_KEY or GATEWAY_API_KEYS is required"):
        GatewaySettings.from_env()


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
    assert MAX_CHAT_IMAGE_REQUEST_BYTES == 262144
    assert MAX_CHAT_IMAGE_REQUEST_BYTES <= MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES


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
    assert not {name for name in imported if name.startswith("scr") and not name.startswith("scr.gpu_modal")}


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
    _gateway_environment(monkeypatch, BGE_SERVER_URL='http://127.0.0.2:8080', RERANKER_SERVER_URL='http://127.0.0.2:8080',
        GATEWAY_REPLICAS='2', GATEWAY_POOL_OVERRIDES='embedding+rerank=16/8',
        GATEWAY_POOL_MAX_INFLIGHT='12', GATEWAY_POOL_INTERACTIVE_RESERVE='6', GATEWAY_BREAKER_FAILURE_THRESHOLD='3')
    settings = GatewaySettings.from_env()
    assert settings.pool_overrides == (('embedding+rerank', 16, 8),)
    assert settings.replicas == 2 and settings.breaker_failure_threshold == 3
    retrieval = next(p for p in gateway_config.plan_admission(settings).pools if p.label == 'embedding+rerank')
    assert (retrieval.capacity, retrieval.interactive_reserve, retrieval.batch_ceiling) == (8, 4, 4)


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
        ("GATEWAY_POOL_QUEUE_WAIT_SECONDS", "6", "at most 5"),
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


def test_proxy_token_file_takes_precedence_and_is_not_rendered(monkeypatch, tmp_path):
    _gateway_environment(monkeypatch)
    token = tmp_path / 'proxy-token'
    token.write_text('synthetic-mounted-token')
    monkeypatch.setenv('MODAL_PROXY_TOKEN_FILE', str(token))
    settings = GatewaySettings.from_env()
    assert settings.modal_proxy_token == 'synthetic-mounted-token'
    assert 'synthetic-mounted-token' not in repr(settings)


@pytest.mark.parametrize('content', ['', 'token with spaces', 'token\nsecond-line'])
def test_invalid_mounted_token_never_falls_back_to_environment(monkeypatch, tmp_path, content):
    _gateway_environment(monkeypatch)
    token = tmp_path / 'proxy-token'
    token.write_text(content)
    monkeypatch.setenv('MODAL_PROXY_TOKEN_FILE', str(token))
    with pytest.raises(ValueError, match='TOKEN_FILE'):
        GatewaySettings.from_env()


def test_missing_token_file_fails_closed_even_with_environment_token(monkeypatch, tmp_path):
    _gateway_environment(monkeypatch)
    monkeypatch.setenv('MODAL_PROXY_TOKEN_FILE', str(tmp_path / 'absent'))
    with pytest.raises(ValueError, match='TOKEN_FILE'):
        GatewaySettings.from_env()


def test_ci_modal_credentials_never_replace_runtime_proxy_token(monkeypatch):
    _gateway_environment(monkeypatch, MODAL_PROXY_TOKEN='')
    monkeypatch.setenv('MODAL_TOKEN_ID', 'synthetic-ci-token-id')
    monkeypatch.setenv('MODAL_TOKEN_SECRET', 'synthetic-ci-secret')
    with pytest.raises(ValueError, match='MODAL_PROXY_TOKEN'):
        GatewaySettings.from_env()


def test_missing_deployment_manifest_fails_closed(monkeypatch, tmp_path):
    _gateway_environment(monkeypatch)
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(tmp_path / 'absent.toml'))
    with pytest.raises(ValueError, match='manifest'):
        GatewaySettings.from_env()


@pytest.mark.parametrize('destination', ['https://openai.com', 'https://other--generation.modal.run',
    'https://university--generation.modal.run/redirect', 'http://university--generation.modal.run'])
def test_generation_egress_is_exact_manifest_url(monkeypatch, destination):
    _gateway_environment(monkeypatch, MEDMO_SERVER_URL=destination)
    with pytest.raises(ValueError, match='manifest Modal URL'):
        GatewaySettings.from_env()


@pytest.mark.parametrize('destination', ['https://openai.com', 'https://university--generation.modal.run',
    'http://0.0.0.0:8080', 'http://user:secret@retrieval:8080', 'http://retrieval:8080/?redirect=1'])
def test_retrieval_must_remain_local(monkeypatch, destination):
    _gateway_environment(monkeypatch, BGE_SERVER_URL=destination)
    with pytest.raises(ValueError, match='local retrieval'):
        GatewaySettings.from_env()


def test_all_retrieval_routes_can_use_one_configured_local_service(monkeypatch):
    _gateway_environment(monkeypatch)
    monkeypatch.setenv('LOCAL_RETRIEVAL_URL', 'http://retrieval:8080')
    settings = GatewaySettings.from_env()
    assert settings.embedding_url == settings.reranker_url == settings.hybrid_embedding_url == 'http://retrieval:8080'


@pytest.mark.parametrize('suffix', ['', '/', ':443', '?', '#', '\n'])
def test_direct_generation_url_requires_exact_unmodified_manifest_pin(monkeypatch, approved_manifest, suffix):
    url = 'https://university--university-assistant-generation-prod-server.eu-west.modal.direct'
    approved_manifest.write_text(approved_manifest.read_text().replace('https://university--generation.modal.run', url))
    _gateway_environment(monkeypatch, MEDMO_SERVER_URL=url + suffix)
    if suffix:
        with pytest.raises(ValueError, match='manifest Modal URL'):
            GatewaySettings.from_env()
    else:
        assert GatewaySettings.from_env().medmo_url == url
