from __future__ import annotations

import pytest

from scr.gpu_modal.gateway.config import GatewaySettings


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
