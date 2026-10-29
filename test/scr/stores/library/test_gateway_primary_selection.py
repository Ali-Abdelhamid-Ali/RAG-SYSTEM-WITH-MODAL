"""Primary Gateway principal selection for signed retrieval-side clients."""
from __future__ import annotations

import httpx
import pytest

from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker
from scr.stores.library.query_rewriter import ModalMedMoQueryRewriter


def _dual_auth() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080",
        keys=(
            ServiceKey("gateway-primary", ServicePurpose.GATEWAY, "raven.localhost", b"p" * 32),
            ServiceKey("gateway-auxiliary", ServicePurpose.GATEWAY, "raven.localhost", b"a" * 32),
        ),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )


def _signature_key_id(headers: dict[str, str]) -> str:
    value = next(value for name, value in headers.items() if name.lower() == "signature-input")
    return value.split('keyid="', 1)[1].split('"', 1)[0]


def test_signed_retrieval_clients_choose_configured_primary_with_dual_gateway_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local configuration signing never chooses an arbitrary active key or sends HTTP."""
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    monkeypatch.setenv("RAVEN_CHAT_GATEWAY_KEY_ID", "gateway-primary")
    sent: list[httpx.Request] = []
    client = httpx.Client(transport=httpx.MockTransport(lambda request: sent.append(request) or pytest.fail("HTTP must not run")))
    auth = _dual_auth()
    providers = (
        ModalBGEEmbeddingProvider(http_client=client, service_auth_settings=auth),
        ModalBGEHybridEmbeddingProvider(http_client=client, service_auth_settings=auth),
        ModalBGEReranker(http_client=client, service_auth_settings=auth),
    )
    try:
        for provider in providers:
            provider.validate_configuration()
            body, headers = provider._gateway_request({"model": "test", "input": ["configured"]})
            assert body
            assert _signature_key_id(headers) == "gateway-primary"
        rewriter = ModalMedMoQueryRewriter(
            http_client=client, service_auth_settings=auth, gateway_url="http://gateway.internal:8000",
            site="raven.localhost", model="medmo-8b-fp8", request_timeout_seconds=12,
        )
        rewriter.validate_configuration()
        assert _signature_key_id(rewriter._signed_headers(b"{}")) == "gateway-primary"
    finally:
        client.close()
    assert sent == []


@pytest.mark.parametrize("provider", [ModalBGEEmbeddingProvider, ModalBGEHybridEmbeddingProvider, ModalBGEReranker])
def test_dual_gateway_keys_without_configured_primary_fail_closed_before_http(monkeypatch: pytest.MonkeyPatch, provider) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    monkeypatch.delenv("RAVEN_CHAT_GATEWAY_KEY_ID", raising=False)
    sent: list[httpx.Request] = []
    http = httpx.Client(transport=httpx.MockTransport(lambda request: sent.append(request) or pytest.fail("HTTP must not run")))
    instance = provider(http_client=http, service_auth_settings=_dual_auth())
    try:
        with pytest.raises(RuntimeError, match="signing is unavailable"):
            instance.validate_configuration()
    finally:
        http.close()
    assert sent == []
