"""Each gateway request ends in one safe line with its request id, route and refusal reason.

Plan 2026-11-10 (phase 1): a refusal (rate limit, pool, circuit, readiness)
names a fixed reason; a circuit transition and a 503 retry each write a line;
the former free-text ``LOGGER`` lines are gone.  Fake upstreams only.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import scr.gpu_modal.gateway.admission as admission
import scr.gpu_modal.gateway.app as gateway_app
from scr.gpu_modal.gateway.admission import CircuitBreaker
from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.config import GatewaySettings
from scr.observability import _safe_payload

KEY = "a" * 32
AUTH = {"Authorization": "Bearer " + KEY}
REQUEST_ID = "4b1f6c0e-2d1a-4f7e-9a51-0c4d2b7e8f10"
STUDENT_TEXT = "private student question about myocarditis"


def _settings(**overrides: object) -> GatewaySettings:
    base = GatewaySettings(
        api_key=KEY, api_keys=(KEY,), modal_proxy_token="modal-proxy-token",
        medmo_url="https://chat.example.invalid", embedding_url="https://retrieval.example.invalid",
        reranker_url="https://retrieval.example.invalid",
        cold_start_retry_budget_seconds=5, cold_start_retry_max_attempts=2,
    )
    return replace(base, **overrides)


class _Upstream(httpx.AsyncBaseTransport):
    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.routes[(request.method, request.url.path)]
        outcome = outcome(request) if callable(outcome) else outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    captured: list[tuple[str, dict[str, Any]]] = []

    def sink(event: str, **fields: Any) -> bool:
        captured.append((event, fields))
        return True

    monkeypatch.setattr(gateway_app, "log_metric", sink)
    monkeypatch.setattr(admission, "log_metric", sink)
    return captured


def _request_line(lines: list[tuple[str, dict[str, Any]]], request_id: str) -> dict[str, Any]:
    [line] = [
        fields for _, fields in lines
        if fields.get("stage") == "http_request" and fields.get("request_id") == request_id
    ]
    return line


def test_a_request_line_carries_the_callers_id_route_and_status(lines) -> None:
    upstream = _Upstream({("POST", "/v1/embeddings"): httpx.Response(200, json={"data": []})})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.post(
            "/v1/embeddings", headers={**AUTH, "X-Request-ID": REQUEST_ID}, json={"input": [STUDENT_TEXT]},
        )

    assert response.status_code == 200
    line = _request_line(lines, REQUEST_ID)
    assert line["route_label"] == "embedding" and line["http_status"] == 200 and "refusal_reason" not in line
    # The upstream hop carries the same id.
    assert upstream.requests[0].headers["X-Request-ID"] == REQUEST_ID
    payload = _safe_payload("stage_end", line)
    assert payload["route_label"] == "embedding" and payload["request_id"] == REQUEST_ID
    assert STUDENT_TEXT not in repr(lines)


def test_a_silent_rate_limit_refusal_now_names_its_reason(lines) -> None:
    upstream = _Upstream({("POST", "/v1/embeddings"): httpx.Response(200, json={"data": []})})
    settings = _settings(rate_limit_requests_per_minute=4, rate_limit_interactive_reserve_per_minute=2)
    with TestClient(create_app(settings, transport=upstream)) as client:
        responses = [
            client.post(
                "/v1/embeddings", headers={**AUTH, "X-RAG-Priority": "batch", "X-Request-ID": f"batch-{index}"},
                json={"input": ["x"]},
            )
            for index in range(3)
        ]

    assert [response.status_code for response in responses] == [200, 200, 429]
    line = _request_line(lines, "batch-2")
    assert line["refusal_reason"] == "rate_limit" and line["http_status"] == 429
    assert _safe_payload("stage_failure", line)["refusal_reason"] == "rate_limit"


def test_an_unauthenticated_request_is_named(lines) -> None:
    with TestClient(create_app(_settings(), transport=_Upstream({}))) as client:
        response = client.post("/v1/embeddings", headers={"X-Request-ID": REQUEST_ID}, json={"input": ["x"]})

    assert response.status_code == 401
    assert _request_line(lines, REQUEST_ID)["refusal_reason"] == "unauthenticated"


def test_an_open_circuit_logs_its_transition_and_the_refused_request_names_it(lines) -> None:
    upstream = _Upstream({("POST", "/v1/embeddings"): lambda _: httpx.ConnectError("synthetic")})
    settings = _settings(breaker_failure_threshold=2, breaker_open_seconds=30)
    with TestClient(create_app(settings, transport=upstream)) as client:
        for index in range(2):
            client.post("/v1/embeddings", headers={**AUTH, "X-Request-ID": f"fail-{index}"}, json={"input": ["x"]})
        refused = client.post("/v1/embeddings", headers={**AUTH, "X-Request-ID": REQUEST_ID}, json={"input": ["x"]})

    assert refused.status_code == 503
    assert _request_line(lines, REQUEST_ID)["refusal_reason"] == "circuit_open"
    assert _request_line(lines, "fail-0")["refusal_reason"] == "upstream_unreachable"
    [transition] = [fields for _, fields in lines if fields.get("transition") == "circuit_open"]
    assert transition["route_label"] == "embedding_rerank" and transition["count"] == 2
    payload = _safe_payload("medmo_gateway", transition)
    assert payload["transition"] == "circuit_open" and payload["route_label"] == "embedding_rerank"


def test_a_503_retry_writes_a_line_with_its_attempt(lines) -> None:
    responses = iter([httpx.Response(503, json={"status": "warming"}), httpx.Response(200, json={"data": []})])
    upstream = _Upstream({("POST", "/v1/embeddings"): lambda _: next(responses)})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.post("/v1/embeddings", headers={**AUTH, "X-Request-ID": REQUEST_ID}, json={"input": ["x"]})

    assert response.status_code == 200
    [retry] = [fields for _, fields in lines if fields.get("stage") == "retry"]
    assert retry == {
        "stage": "retry", "trace_id": retry["trace_id"], "request_id": REQUEST_ID, "provider": "gateway",
        "route_label": "embedding", "refusal_reason": "upstream_503", "http_status": 503,
        "retry_count": 1, "duration_ms": retry["duration_ms"],
    }


def test_a_circuit_transition_line_never_needs_a_request() -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    original = admission.log_metric
    admission.log_metric = lambda event, **fields: captured.append((event, fields)) or True
    try:
        breaker = CircuitBreaker(
            "chat", failure_threshold=1, open_seconds=10, half_open_max_probes=1, close_successes=1,
            clock=lambda: 0.0,
        )
        breaker.record_failure()
    finally:
        admission.log_metric = original

    assert captured == [("medmo_gateway", {
        "stage": "admission", "provider": "gateway", "route_label": "chat",
        "transition": "circuit_open", "count": 1,
    })]


def test_the_gateway_has_no_free_text_logger_lines_left() -> None:
    from pathlib import Path

    source = Path(gateway_app.__file__).read_text()
    assert "LOGGER.info(" not in source and "LOGGER.warning(" not in source
