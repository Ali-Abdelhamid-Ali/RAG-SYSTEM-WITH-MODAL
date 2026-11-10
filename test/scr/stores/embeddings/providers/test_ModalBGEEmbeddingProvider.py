"""Wire contracts for the signed BGE-M3 gateway client."""

from __future__ import annotations

import json

import httpx
import pytest

from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
import scr.stores.embeddings.providers.ModalBGEEmbeddingProvider as embedding_module


def _settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def test_embed_texts_signs_exact_utf8_body_for_gateway_without_bearer(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.25, -0.5]}]})

    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "unused-in-signed-mode")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.embed_texts(["لغة عربية"]) == [[0.25, -0.5]]
    finally:
        http.close()

    assert len(seen) == 1
    request = seen[0]
    assert request.url == httpx.URL("http://gateway.internal:8000/v1/embeddings")
    assert json.loads(request.content) == {"model": "bge-m3", "input": ["لغة عربية"]}
    assert "\\u" not in request.content.decode("utf-8")
    assert "signature" in request.headers
    assert "signature-input" in request.headers
    assert "authorization" not in request.headers


def test_signed_embedding_does_not_require_legacy_bearer_key(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.delenv("MODEL_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})
        )
    )
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.embed_texts(["one"]) == [[1.0]]
    finally:
        http.close()


def test_embedding_forwards_active_traceparent_after_signing(monkeypatch) -> None:
    seen: list[httpx.Request] = []
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    monkeypatch.setattr(embedding_module, "outbound_trace_headers", lambda: {
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    })
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})
        )
    )
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.embed_texts(["one"]) == [[1.0]]
    finally:
        http.close()

    assert seen[0].headers["traceparent"] == "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    assert "traceparent" not in seen[0].headers["signature-input"].lower()


@pytest.mark.parametrize(
    ("ambient", "expected"),
    [
        ({"request_id": "req-1", "run_id": "run-2", "job_id": "job-3"}, "req-1"),
        ({"run_id": "run-2", "job_id": "job-3"}, "run-2"),
        ({"job_id": "job-3"}, "job-3"),
        ({}, None),
    ],
)
def test_embedding_sends_the_ambient_request_id_after_signing(monkeypatch, ambient, expected) -> None:
    """The gateway and GPU log the caller's id instead of a random one (plan 2026-11-10)."""
    from scr.observability import correlation_context

    seen: list[httpx.Request] = []
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})
        )
    )
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        with correlation_context(**ambient):
            assert provider.embed_texts(["one"]) == [[1.0]]
    finally:
        http.close()

    assert seen[0].headers.get("X-Request-ID") == expected
    assert "x-request-id" not in seen[0].headers["signature-input"].lower()


def test_validate_configuration_signs_locally_without_sending_a_gateway_request(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    requests: list[httpx.Request] = []
    http = httpx.Client(transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(500)))
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        provider.validate_configuration()
    finally:
        http.close()
    assert requests == []


def test_embed_texts_rejects_duplicate_indexes(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [1.0]}, {"index": 0, "embedding": [2.0]}]},
            )
        )
    )
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
    try:
        import pytest

        with pytest.raises(RuntimeError, match="response is invalid"):
            provider.embed_texts(["one", "two"])
    finally:
        http.close()


@pytest.mark.parametrize("status", [429, 503])
def test_a_marked_refusal_raises_the_requeueable_subtype(monkeypatch, status: int) -> None:
    from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import (
        BGEProviderNotDispatched,
        BGEProviderUnavailable,
    )

    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    responses = {
        "marked": httpx.Response(status, headers={"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "9"}),
        "unmarked": httpx.Response(status, headers={"Retry-After": "9"}),
    }
    for kind, response in responses.items():
        http = httpx.Client(transport=httpx.MockTransport(lambda _request, response=response: response))
        provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_settings())
        try:
            with pytest.raises(BGEProviderUnavailable) as raised:
                provider.embed_texts(["x"])
        finally:
            http.close()
        if kind == "marked":
            assert isinstance(raised.value, BGEProviderNotDispatched)
            assert (raised.value.status_code, raised.value.retry_after_seconds) == (status, 9)
        else:
            # An unmarked refusal may have reached the GPU: never the requeueable type.
            assert not isinstance(raised.value, BGEProviderNotDispatched)
