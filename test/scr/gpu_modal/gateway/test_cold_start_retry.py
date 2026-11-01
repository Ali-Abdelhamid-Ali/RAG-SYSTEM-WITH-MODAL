"""How one logical gateway call behaves when it lands on a cold Modal container.

There is no cost ledger or allocation in front of the gateway (owner decision
2026-11-01).  What remains is the retry behaviour itself: idempotent work and
the readiness probe retry a cold upstream inside the bounded cold-start
window, and generation is never retried after an upstream 503.  Nothing here
touches Modal or opens a real socket.
"""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.config import GatewaySettings

GATEWAY_KEY = "a" * 32


@pytest.fixture(autouse=True)
def _no_real_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on an actual socket while leaving the injected fake transport working."""

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        lambda *args, **kwargs: pytest.fail("no real HTTP transport may run"),
    )
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda *args, **kwargs: pytest.fail("no real HTTP transport may run"),
    )


@pytest.fixture(autouse=True)
def _instant_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The retry schedule's arithmetic is config's business, not this file's."""

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("scr.gpu_modal.gateway.app.asyncio.sleep", no_sleep)


class _Transport(httpx.AsyncBaseTransport):
    """Replays scripted upstream outcomes and records what was dispatched."""

    def __init__(self, outcomes: list[object]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, httpx.Response)
        outcome.request = request
        return outcome


def _settings(**overrides: object) -> GatewaySettings:
    base = GatewaySettings(
        api_key=GATEWAY_KEY,
        api_keys=(GATEWAY_KEY,),
        modal_proxy_token="modal-proxy-token",
        medmo_url="https://medmo.example.invalid",
        embedding_url="https://embedding.example.invalid",
        reranker_url="https://reranker.example.invalid",
        hybrid_embedding_url="https://hybrid.example.invalid",
        cold_start_retry_budget_seconds=60,
        cold_start_retry_max_attempts=12,
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + GATEWAY_KEY}


@pytest.mark.parametrize(
    ("route", "model"),
    [
        ("/v1/embeddings", "bge-m3"),
        ("/v1/rerank", "bge-reranker-v2-m3"),
        ("/v1/hybrid/embeddings", "bge-m3-hybrid-v1"),
    ],
)
def test_an_idempotent_call_retries_a_cold_upstream_until_it_answers(route: str, model: str) -> None:
    cold = [httpx.Response(503, json={"status": "warming"}) for _ in range(8)]
    transport = _Transport([*cold, httpx.Response(200, json={"ok": True})])

    with TestClient(create_app(_settings(), transport=transport)) as client:
        response = client.post(route, headers=_headers(), json={"model": model, "input": ["x"]})

    assert response.status_code == 200
    assert len(transport.requests) == 9


def test_the_readiness_probe_retries_a_booting_container_before_one_generation_post() -> None:
    transport = _Transport(
        [httpx.Response(503, json={"status": "warming"}) for _ in range(5)]
        + [httpx.Response(200, json={"status": "ready"}), httpx.Response(200, json={"ok": True})]
    )

    with TestClient(create_app(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json={"messages": [{"role": "user", "content": "q"}]},
        )

    assert response.status_code == 200
    assert transport.requests == [("GET", "/readyz")] * 6 + [("POST", "/v1/chat/completions")]


def test_a_retryable_probe_transport_failure_is_retried() -> None:
    transport = _Transport(
        [
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )

    with TestClient(create_app(_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_headers(),
            json={"messages": [{"role": "user", "content": "q"}]},
        )

    assert response.status_code == 200
    assert transport.requests == [("GET", "/readyz")] * 3 + [("POST", "/v1/chat/completions")]


@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
def test_generation_is_never_retried_after_an_upstream_503(stream: bool) -> None:
    """A model-side 503 cannot prove generation did not begin, so it is returned."""
    transport = _Transport(
        [
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(503, json={"error": "generation uncertain"}),
            httpx.Response(200, json={"must": "not be dispatched"}),
        ]
    )
    body: dict[str, object] = {"messages": [{"role": "user", "content": "q"}]}
    if stream:
        body["stream"] = True

    with TestClient(create_app(_settings(), transport=transport)) as client:
        response = client.post("/v1/chat/completions", headers=_headers(), json=body)

    assert response.status_code == 503
    assert transport.requests == [("GET", "/readyz"), ("POST", "/v1/chat/completions")]


def test_the_gateway_carries_no_cost_allocation_or_budget_guard() -> None:
    """Owner decision 2026-11-01: no cost cap, ledger or budget anywhere."""
    from pathlib import Path

    import scr.gpu_modal.gateway.app as gateway_app

    source = Path(gateway_app.__file__).read_text(encoding="utf-8")
    for removed in ("_evaluation_allocation", "evaluation_budget", "RAVEN_EVALUATION_BUDGET", "PAID_RESERVATIONS"):
        assert removed not in source, removed


class _TimeoutRecorder(_Transport):
    def __init__(self, outcomes: list[object]) -> None:
        super().__init__(outcomes)
        self.read_timeouts: list[float | None] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.read_timeouts.append(request.extensions.get("timeout", {}).get("read"))
        return await super().handle_async_request(request)


def test_one_attempt_keeps_the_full_request_timeout_whatever_the_short_retry_window() -> None:
    """2026-11-01: the 20 s window bounds only whether another attempt starts.

    A serving upstream's long embedding batch must not be cut at the retry
    window; the long wait for a cold model is the dispatcher's durable queue.
    """
    transport = _TimeoutRecorder([httpx.Response(503, json={}), httpx.Response(200, json={"ok": True})])
    settings = _settings(cold_start_retry_budget_seconds=20, request_timeout_seconds=660)

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post("/v1/embeddings", headers=_headers(), json={"model": "bge-m3", "input": ["x"]})

    assert response.status_code == 200
    assert transport.read_timeouts == [660, 660]


def test_a_cold_model_past_the_short_window_is_refused_fast_and_marked_not_dispatched() -> None:
    """The readiness gate gives the dispatcher a clear 503 not-dispatched to requeue on."""
    transport = _Transport([httpx.Response(503, json={"status": "warming"}) for _ in range(3)])

    with TestClient(create_app(_settings(cold_start_retry_max_attempts=3), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions", headers=_headers(), json={"messages": [{"role": "user", "content": "q"}]},
        )

    assert response.status_code == 503
    assert response.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert transport.requests == [("GET", "/readyz")] * 3
