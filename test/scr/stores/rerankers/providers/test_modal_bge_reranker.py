"""Wire contracts for the signed BGE reranker gateway client."""

from __future__ import annotations

import json

import httpx

from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker
import scr.stores.rerankers.providers.modal_bge_reranker as reranker_module


def _settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def test_score_signs_exact_utf8_body_for_gateway_without_bearer(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.75}]})

    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "unused-in-signed-mode")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.score("لغة عربية", ["وثيقة"]) == [0.75]
    finally:
        http.close()

    assert len(seen) == 1
    request = seen[0]
    assert request.url == httpx.URL("http://gateway.internal:8000/v1/rerank")
    assert json.loads(request.content) == {"model": "bge-reranker-v2-m3", "query": "لغة عربية", "documents": ["وثيقة"]}
    assert "\\u" not in request.content.decode("utf-8")
    assert "signature" in request.headers
    assert "signature-input" in request.headers
    assert "authorization" not in request.headers


def test_signed_reranker_does_not_require_legacy_bearer_key(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.delenv("MODEL_GATEWAY_API_KEY", raising=False)
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.5}]})
        )
    )
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.score("query", ["document"]) == [0.5]
    finally:
        http.close()


def test_reranker_revision_is_request_local_and_optional_for_legacy_score(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    revision = "a" * 40
    http = httpx.Client(transport=httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"model_revision": revision, "data": [{"index": 0, "relevance_score": 0.5}]})
    ))
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        result = provider.score_with_provenance("query", ["document"])
        assert result.scores == (0.5,)
        assert result.model_revision == revision
        assert provider.score("query", ["document"]) == [0.5]
    finally:
        http.close()


def test_reranker_forwards_active_traceparent_after_signing(monkeypatch) -> None:
    seen: list[httpx.Request] = []
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    # The reranker shares the embedding client's correlation headers (2026-11-10).
    import scr.stores.embeddings.providers.ModalBGEEmbeddingProvider as embedding_module

    monkeypatch.setattr(embedding_module, "outbound_trace_headers", lambda: {
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    })
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.5}]})
        )
    )
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        assert provider.score("query", ["document"]) == [0.5]
    finally:
        http.close()

    assert seen[0].headers["traceparent"] == "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    assert "traceparent" not in seen[0].headers["signature-input"].lower()


def test_reranker_sends_the_ambient_request_id(monkeypatch) -> None:
    from scr.observability import correlation_context

    seen: list[httpx.Request] = []
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.5}]})
        )
    )
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        with correlation_context(job_id="job-7f3a"):
            assert provider.score("query", ["document"]) == [0.5]
    finally:
        http.close()

    assert seen[0].headers["X-Request-ID"] == "job-7f3a"
    assert "x-request-id" not in seen[0].headers["signature-input"].lower()


def test_reranker_rejects_duplicate_indexes(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={"data": [{"index": 0, "relevance_score": 0.5}, {"index": 0, "relevance_score": 0.25}]},
            )
        )
    )
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        import pytest

        with pytest.raises(RuntimeError, match="response is invalid"):
            provider.score("query", ["one", "two"])
    finally:
        http.close()


def test_reranker_rejects_scalar_gateway_payload_as_safe_provider_failure(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=7)))
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        import pytest
        with pytest.raises(RuntimeError, match="response is invalid"):
            provider.score("query", ["document"])
    finally:
        http.close()


def test_reranker_rejects_an_unbounded_request_timeout() -> None:
    import pytest

    with pytest.raises(ValueError, match="between 1 and 120"):
        ModalBGEReranker(request_timeout_seconds=121)


def test_reranker_configuration_validation_never_contacts_the_gateway(monkeypatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_settings())
    try:
        provider.validate_configuration()
    finally:
        http.close()
    assert calls == 0


def test_reranker_transport_failure_never_retries_or_returns_fallback(monkeypatch):
    import pytest
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    for failure in ("timeout", "503"):
        calls = []
        responses = []
        def handler(request):
            calls.append(request)
            if failure == "timeout":
                raise httpx.ReadTimeout("private diagnostic content", request=request)
            response = httpx.Response(503, text="private diagnostic content")
            responses.append(response)
            return response
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            provider = ModalBGEReranker(http_client=client, service_auth_settings=_settings())
            with pytest.raises(RuntimeError) as rejected:
                provider.score("question", ["evidence"])
        assert len(calls) == 1
        assert "private diagnostic content" not in str(rejected.value)
        assert all(response.is_closed for response in responses)


def _grouped_provider(monkeypatch, handler):
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return ModalBGEReranker(http_client=http, service_auth_settings=_settings()), http


def test_score_groups_sends_one_request_and_maps_each_group(monkeypatch) -> None:
    """Plan 2026-11-11 wave 2.2c."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"groups": [
            {"data": [{"index": 1, "relevance_score": 0.2}, {"index": 0, "relevance_score": 0.9}]},
            {"data": [{"index": 0, "relevance_score": 0.4}]},
        ], "model_revision": "a" * 40})

    provider, http = _grouped_provider(monkeypatch, handler)
    try:
        results = provider.score_groups([("q1", ["a", "b"]), ("q2", []), ("q3", ["c"])])
    finally:
        http.close()
    assert bodies == [{"model": "bge-reranker-v2-m3", "groups": [
        {"query": "q1", "documents": ["a", "b"]}, {"query": "q3", "documents": ["c"]}]}]
    assert [r.scores for r in results] == [(0.9, 0.2), (), (0.4,)]
    assert results[0].model_revision == "a" * 40


def test_a_refused_grouped_request_is_sent_group_by_group(monkeypatch) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "groups" in body:
            return httpx.Response(400, json={"error": {"message": "bad"}})
        return httpx.Response(200, json={"data": [{"index": 0, "relevance_score": len(body["query"])}]})

    provider, http = _grouped_provider(monkeypatch, handler)
    try:
        results = provider.score_groups([("q", ["a"]), ("qq", ["b"])])
    finally:
        http.close()
    assert [r.scores for r in results] == [(1.0,), (2.0,)]
    assert len(bodies) == 3 and "groups" in bodies[0]


def test_a_cold_model_on_the_grouped_request_raises_with_its_status(monkeypatch) -> None:
    import pytest

    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, json={"error": {"message": "cold"}})

    provider, http = _grouped_provider(monkeypatch, handler)
    try:
        with pytest.raises(RuntimeError, match="status 503") as error:
            provider.score_groups([("q", ["a"]), ("qq", ["b"])])
    finally:
        http.close()
    assert len(calls) == 1 and getattr(error.value, "gateway_status", None) in (503, None)
