"""The gateway relays a backlog scale-out hint to the GPU app (plan 2026-11-10, phase 3.2)."""
from __future__ import annotations

import json
from dataclasses import replace

import httpx
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.config import GatewaySettings

KEY = "a" * 32
AUTH = {"Authorization": "Bearer " + KEY}
SCALE_URL = "https://ws--rag-query-path-inference-gpu-scale.modal.run"


def _settings(**overrides: object) -> GatewaySettings:
    base = GatewaySettings(
        api_key=KEY, api_keys=(KEY,), modal_proxy_token="wk-abc.ws-def",
        medmo_url="https://chat.example.invalid", embedding_url="https://retrieval.example.invalid",
        reranker_url="https://retrieval.example.invalid", gpu_scale_url=SCALE_URL,
    )
    return replace(base, **overrides)


class _Upstream(httpx.AsyncBaseTransport):
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response


def test_a_signed_hint_reaches_the_scale_function_with_web_function_proxy_auth() -> None:
    upstream = _Upstream(httpx.Response(200, json={"min_containers": 3, "expires_at": 1.0}))
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.post("/v1/gpu/scale", headers=AUTH, json={"min_containers": 3, "ttl_seconds": 600})
    assert response.status_code == 200 and response.json()["min_containers"] == 3
    [sent] = upstream.requests
    assert str(sent.url) == SCALE_URL
    assert sent.headers["Modal-Key"] == "wk-abc" and sent.headers["Modal-Secret"] == "ws-def"
    assert json.loads(sent.content) == {"min_containers": 3, "ttl_seconds": 600}


def test_an_unsigned_or_invalid_hint_never_reaches_modal() -> None:
    upstream = _Upstream(httpx.Response(200, json={}))
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        assert client.post("/v1/gpu/scale", json={"min_containers": 3, "ttl_seconds": 600}).status_code == 401
        assert client.post("/v1/gpu/scale", headers=AUTH, json={"min_containers": 99, "ttl_seconds": 600}).status_code == 400
        assert client.post("/v1/gpu/scale", headers=AUTH, json={"min_containers": 2, "ttl_seconds": 5}).status_code == 400
    assert upstream.requests == []


def test_scale_out_is_off_without_the_url() -> None:
    upstream = _Upstream(httpx.Response(200, json={}))
    with TestClient(create_app(_settings(gpu_scale_url=""), transport=upstream)) as client:
        response = client.post("/v1/gpu/scale", headers=AUTH, json={"min_containers": 2, "ttl_seconds": 600})
    assert response.status_code == 503 and upstream.requests == []


def test_a_saturated_gpu_server_does_not_open_the_circuit() -> None:
    """Plan 2026-11-10: admission_full 503s are backpressure, not failures."""

    from scr.gpu_modal.gateway.app import _upstream_failed

    saturated = httpx.Response(503, headers={"X-RAG-Refusal": "admission_full"})
    assert _upstream_failed(saturated) is False
    assert _upstream_failed(httpx.Response(503)) is True
    assert _upstream_failed(httpx.Response(500)) is True
    assert _upstream_failed(httpx.Response(200)) is False


def test_a_relayed_admission_refusal_tells_the_caller_it_was_never_dispatched() -> None:
    """2026-11-29: a GPU ``admission_full`` 503 reached the client unmarked and left an answer ``uncertain``."""

    from scr.gpu_modal.gateway.app import DISPATCH_STATE_HEADER, _relayed_refusal_headers

    saturated = httpx.Response(503, headers={"X-RAG-Refusal": "admission_full", "Retry-After": "2"})
    assert _relayed_refusal_headers(saturated) == {"Retry-After": "2", DISPATCH_STATE_HEADER: "not-dispatched"}
    assert _relayed_refusal_headers(httpx.Response(503, headers={"X-RAG-Refusal": "admission_full"}))["Retry-After"] == "1"
    unreached = httpx.Response(503, headers={"X-RAG-Refusal": "sglang_not_reached"})
    assert _relayed_refusal_headers(unreached)[DISPATCH_STATE_HEADER] == "not-dispatched"
    # Any other 5xx may follow real work on the GPU: it stays unmarked.
    assert _relayed_refusal_headers(httpx.Response(503)) == {}
    assert _relayed_refusal_headers(httpx.Response(500)) == {}
    assert _relayed_refusal_headers(httpx.Response(200)) == {}
