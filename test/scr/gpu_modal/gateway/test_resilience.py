"""Gateway priority contract, circuit breaker, fallback seam, readiness and metering.

Every upstream here is a fake transport; ``conftest.py`` fails any test that
reaches a real HTTP transport.  Nothing here makes or permits a paid call: the
ledger tests use a synthetic, already-approved allocation in ``tmp_path``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from scr.gpu_modal.gateway import telemetry
from scr.gpu_modal.gateway.app import FALLBACK_HANDLERS, create_app
from scr.gpu_modal.gateway.config import (
    ENABLED_FALLBACK_POLICIES,
    UNAVAILABLE_FALLBACK_POLICIES,
    GatewaySettings,
    plan_admission,
)

KEY = "a" * 32
KEY_ID = sha256(KEY.encode("ascii")).hexdigest()[:12]
AUTH = {"Authorization": "Bearer " + KEY}
CHAT_URL = "https://chat-pool.example.invalid"
RETRIEVAL_URL = "https://retrieval-pool.example.invalid"
STUDENT_TEXT = "private student question about myocarditis"


def _settings(**overrides: object) -> GatewaySettings:
    base = GatewaySettings(
        api_key=KEY, api_keys=(KEY,), modal_proxy_token="modal-proxy-token",
        medmo_url=CHAT_URL, embedding_url=RETRIEVAL_URL, reranker_url=RETRIEVAL_URL,
        cold_start_retry_budget_seconds=5, cold_start_retry_max_attempts=1,
    )
    return replace(base, **overrides)


class _Upstream(httpx.AsyncBaseTransport):
    """Route-keyed fake upstream recording ``(method, host, path)``."""

    def __init__(self, routes: dict[tuple[str, str], object]) -> None:
        self.routes = routes
        self.requests: list[tuple[str, str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.host, request.url.path))
        outcome = self.routes[(request.method, request.url.path)]
        if callable(outcome):
            outcome = outcome(request)
        if isinstance(outcome, Exception):
            raise outcome
        assert isinstance(outcome, httpx.Response)
        return outcome


def _sample(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# --- the priority header contract --------------------------------------------


@pytest.mark.parametrize("value", ["Batch", "bulk", "", "interactive,batch"])
def test_an_unknown_priority_class_is_refused_before_any_upstream_request(value: str) -> None:
    upstream = _Upstream({})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.post("/v1/embeddings", headers={**AUTH, "X-RAG-Priority": value}, json={"input": ["x"]})
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["type"] == "invalid_request_error"
    assert upstream.requests == []


def test_duplicate_priority_headers_are_refused_and_auth_still_comes_first() -> None:
    upstream = _Upstream({})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        duplicate = client.post(
            "/v1/embeddings",
            headers=[("Authorization", "Bearer " + KEY), ("X-RAG-Priority", "batch"), ("X-RAG-Priority", "batch")],
            json={"input": ["x"]},
        )
        unauthenticated = client.post("/v1/embeddings", headers={"X-RAG-Priority": "nonsense"}, json={"input": ["x"]})
    assert duplicate.status_code == 400
    assert unauthenticated.status_code == 401
    assert upstream.requests == []


def test_rate_limit_refuses_batch_with_retry_after_while_interactive_keeps_its_reserve() -> None:
    upstream = _Upstream({("POST", "/v1/embeddings"): lambda _: httpx.Response(200, json={"data": []})})
    settings = _settings(rate_limit_requests_per_minute=4, rate_limit_interactive_reserve_per_minute=2)
    before = _sample(
        "gateway_admission_refusals_total",
        {"pool": "embedding+rerank", "priority": "batch", "reason": "rate_limit"},
    )
    with TestClient(create_app(settings, transport=upstream)) as client:
        batch = [
            client.post("/v1/embeddings", headers={**AUTH, "X-RAG-Priority": "batch"}, json={"input": ["x"]})
            for _ in range(3)
        ]
        interactive = [client.post("/v1/embeddings", headers=AUTH, json={"input": ["x"]}) for _ in range(2)]
    assert [response.status_code for response in batch] == [200, 200, 429]
    assert batch[2].headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert int(batch[2].headers["Retry-After"]) >= 1
    assert [response.status_code for response in interactive] == [200, 200]
    assert _sample(
        "gateway_admission_refusals_total",
        {"pool": "embedding+rerank", "priority": "batch", "reason": "rate_limit"},
    ) == before + 1


# --- circuit breaker ---------------------------------------------------------


def _approved_allocation(tmp_path, monkeypatch, *, embedding: int) -> object:
    historical = tmp_path / "historical.json"
    historical.write_text(json.dumps({"version": 1, "limit": 60, "attempts": []}))
    historical.chmod(0o600)
    policy = "b" * 64
    now = datetime.now(timezone.utc)
    allocation = tmp_path / "allocation.json"
    allocation.write_text(json.dumps({
        "version": 2, "allocation_id": "synthetic-breaker", "approval": "explicitly-approved",
        "policy_digest": policy, "historical_ledger_sha256": sha256(historical.read_bytes()).hexdigest(),
        "historical_ledger_path": str(historical), "starts_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "limits": {"answer": 0, "auxiliary": 0, "embedding": embedding, "rerank": 0},
        "estimated_micro_usd_per_call": {"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
        "max_estimated_micro_usd": 10, "auxiliary_key_ids": [],
    }))
    allocation.chmod(0o600)
    monkeypatch.setenv("RAVEN_EVALUATION_BUDGET_V2_ENABLED", "true")
    monkeypatch.setenv("RAVEN_EVALUATION_ALLOCATION_PATH", str(allocation))
    monkeypatch.setenv("RAVEN_EVALUATION_POLICY_DIGEST", policy)
    return allocation.with_name(allocation.name + ".ledger.json")


def test_an_open_circuit_refuses_fast_and_explicitly_without_dispatch_or_a_ledger_unit(tmp_path, monkeypatch) -> None:
    ledger = _approved_allocation(tmp_path, monkeypatch, embedding=5)
    upstream = _Upstream({
        ("POST", "/v1/embeddings"): lambda _: httpx.ConnectError("synthetic refused connection"),
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(200, json={"choices": []}),
    })
    settings = _settings(breaker_failure_threshold=2, breaker_open_seconds=30)
    with TestClient(create_app(settings, transport=upstream)) as client:
        failures = [client.post("/v1/embeddings", headers=AUTH, json={"input": ["x"]}) for _ in range(2)]
        refused = client.post("/v1/embeddings", headers=AUTH, json={"input": ["x"]})
        dispatched = len(upstream.requests)
        state = client.app.state.breakers["embedding+rerank"].state
        rerank = client.post("/v1/rerank", headers=AUTH, json={"query": "q", "documents": ["d"]})
        readyz = client.get("/readyz")

    assert [response.status_code for response in failures] == [502, 502]
    assert all(response.headers["X-RAG-Fallback"] == "graceful_error" for response in failures)
    assert state == "open"
    assert refused.status_code == 503
    assert refused.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert refused.headers["X-RAG-Fallback"] == "graceful_error"
    assert 1 <= int(refused.headers["Retry-After"]) <= 30
    # The same pool's other route is refused too; nothing more reached upstream
    # for that pool, and no unit was committed for any refusal.
    assert rerank.status_code == 503
    assert dispatched == 2
    assert [path for _, _, path in upstream.requests].count("/v1/embeddings") == 2
    assert [path for _, _, path in upstream.requests].count("/v1/rerank") == 0
    rows = json.loads(ledger.read_text())["reservations"]
    assert [row["attempt_id"].rsplit(":", 1)[1] for row in rows] == ["dispatch", "dispatch"]
    assert readyz.status_code == 503
    assert readyz.json()["pools"]["embedding+rerank"] == {"upstream": "circuit_open", "circuit": "open"}


def test_a_ledger_refusal_is_not_an_upstream_failure_and_never_opens_the_circuit(tmp_path, monkeypatch) -> None:
    _approved_allocation(tmp_path, monkeypatch, embedding=0)
    upstream = _Upstream({})
    settings = _settings(breaker_failure_threshold=1)
    with TestClient(create_app(settings, transport=upstream)) as client:
        responses = [client.post("/v1/embeddings", headers=AUTH, json={"input": ["x"]}) for _ in range(3)]
        state = client.app.state.breakers["embedding+rerank"].state
    assert [response.status_code for response in responses] == [503, 503, 503]
    assert all("X-RAG-Fallback" not in response.headers for response in responses)
    assert all("X-RAG-Dispatch-State" not in response.headers for response in responses)
    assert state == "closed"
    assert upstream.requests == []


def test_generation_is_never_retried_and_a_relayed_upstream_503_counts_towards_the_circuit() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(503, json={"detail": "busy"}),
    })
    settings = _settings(breaker_failure_threshold=2, cold_start_retry_max_attempts=24)
    with TestClient(create_app(settings, transport=upstream)) as client:
        relayed = [
            client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "q"}]})
            for _ in range(2)
        ]
        refused = client.post(
            "/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "q"}], "stream": True},
        )
    assert [response.status_code for response in relayed] == [503, 503]
    # A relayed post-dispatch 503 is ambiguous: never marked safe to requeue.
    assert all("X-RAG-Dispatch-State" not in response.headers for response in relayed)
    assert [path for _, _, path in upstream.requests].count("/v1/chat/completions") == 2
    assert refused.status_code == 503
    assert refused.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert len(upstream.requests) == 3  # one readiness GET (cached) + two POSTs; the refusal sent nothing


def test_readiness_refusal_counts_as_failure_and_carries_both_markers() -> None:
    upstream = _Upstream({("GET", "/readyz"): lambda _: httpx.Response(503, json={"status": "unavailable"})})
    with TestClient(create_app(_settings(breaker_failure_threshold=5), transport=upstream)) as client:
        response = client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "q"}]})
        failures = client.app.state.breakers["chat"].consecutive_failures
    assert response.status_code == 503
    assert response.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert response.headers["X-RAG-Fallback"] == "graceful_error"
    assert failures == 1


# --- the fallback seam ---------------------------------------------------------


def test_graceful_error_is_the_only_enabled_fallback_and_the_others_refuse_with_their_reason() -> None:
    assert set(FALLBACK_HANDLERS) == set(ENABLED_FALLBACK_POLICIES) == {"graceful_error"}
    assert set(UNAVAILABLE_FALLBACK_POLICIES) == {"smaller_model", "external_api", "cached_answer"}
    for policy, reason in UNAVAILABLE_FALLBACK_POLICIES.items():
        with pytest.raises(ValueError, match=re.escape(reason)):
            plan_admission(_settings(fallback_policy=policy))
    with pytest.raises(ValueError, match="must be graceful_error"):
        plan_admission(_settings(fallback_policy="retry_forever"))


# --- readiness that verifies the model ------------------------------------------


def test_readyz_is_not_ready_when_every_upstream_is_dead_and_names_no_url() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.ConnectError("dead"),
        ("GET", "/health"): lambda _: httpx.ConnectError("dead"),
    })
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.get("/readyz?probe=upstream")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready" and body["verified"] is True
    assert body["pools"] == {
        "chat": {"upstream": "not_ready", "circuit": "closed"},
        "embedding+rerank": {"upstream": "not_ready", "circuit": "closed"},
    }
    assert "invalid" not in response.text
    # A chat pool proves its models via /readyz; a standalone retrieval pool via /health.
    assert sorted((host, path) for _, host, path in upstream.requests) == [
        ("chat-pool.example.invalid", "/readyz"), ("retrieval-pool.example.invalid", "/health"),
    ]


def test_readyz_probe_result_is_cached_for_the_configured_window() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("GET", "/health"): lambda _: httpx.Response(200, json={"status": "ok"}),
    })
    with TestClient(create_app(_settings(readyz_cache_seconds=60), transport=upstream)) as client:
        first = client.get("/readyz?probe=upstream")
        second = client.get("/readyz?probe=upstream")
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json()["status"] == "ready"
    assert len(upstream.requests) == 2  # one probe per pool, then the cache


def test_one_dead_pool_makes_the_gateway_not_ready() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("GET", "/health"): lambda _: httpx.Response(503, json={"status": "loading"}),
    })
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.get("/readyz?probe=upstream")
    assert response.status_code == 503
    assert response.json()["pools"]["chat"]["upstream"] == "ready"
    assert response.json()["pools"]["embedding+rerank"]["upstream"] == "not_ready"


def test_probing_disabled_or_under_the_ledger_never_contacts_an_upstream(tmp_path, monkeypatch) -> None:
    upstream = _Upstream({})
    with TestClient(create_app(_settings(readyz_probe_upstreams=False), transport=upstream)) as client:
        disabled = client.get("/readyz")
    _approved_allocation(tmp_path, monkeypatch, embedding=1)
    with TestClient(create_app(_settings(readyz_probe_upstreams=True), transport=upstream)) as client:
        ledgered = client.get("/readyz")
        # Under the ledger even the explicit wake path contacts nothing.
        ledgered_explicit = client.get("/readyz?probe=upstream")
    for response in (disabled, ledgered, ledgered_explicit):
        assert response.status_code == 200
        assert response.json()["verified"] is False
        assert {pool["upstream"] for pool in response.json()["pools"].values()} == {"unverified"}
    assert upstream.requests == []


def test_the_default_healthcheck_never_contacts_an_upstream() -> None:
    """Shallow by default: neither ``/healthz`` nor a plain ``/readyz`` can wake Modal."""

    assert _settings().readyz_probe_upstreams is False  # the dataclass default, not an override
    upstream = _Upstream({})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        liveness = [client.get("/healthz") for _ in range(3)]
        readiness = [client.get("/readyz") for _ in range(3)]
    assert [response.status_code for response in liveness] == [200, 200, 200]
    for response in readiness:
        assert response.status_code == 200
        assert response.json()["verified"] is False
        assert {pool["upstream"] for pool in response.json()["pools"].values()} == {"unverified"}
    assert upstream.requests == []


def test_the_explicit_probe_wakes_the_upstreams_and_the_cache_bounds_it() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(503, json={"status": "loading"}),
        ("GET", "/health"): lambda _: httpx.Response(200, json={"status": "ok"}),
    })
    with TestClient(create_app(_settings(readyz_cache_seconds=60), transport=upstream)) as client:
        responses = [client.get("/readyz?probe=upstream") for _ in range(5)]
    assert {response.status_code for response in responses} == {503}
    assert responses[0].json()["verified"] is True
    assert responses[0].json()["pools"]["chat"] == {"upstream": "not_ready", "circuit": "closed"}
    # Five explicit probes, one upstream contact per pool: the cache is the rate limit.
    assert sorted((host, path) for _, host, path in upstream.requests) == [
        ("chat-pool.example.invalid", "/readyz"), ("retrieval-pool.example.invalid", "/health"),
    ]


@pytest.mark.parametrize("query", ["probe=upstreams", "probe=", "probe=true", "probe=upstream&probe=upstream"])
def test_an_unknown_probe_request_is_refused_without_contacting_an_upstream(query: str) -> None:
    upstream = _Upstream({})
    with TestClient(create_app(_settings(readyz_probe_upstreams=True), transport=upstream)) as client:
        response = client.get("/readyz?" + query)
    assert response.status_code == 400
    assert response.json()["detail"]["error"]["type"] == "invalid_request_error"
    assert upstream.requests == []


def test_opting_in_makes_a_plain_readyz_probe_as_before() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("GET", "/health"): lambda _: httpx.Response(200, json={"status": "ok"}),
    })
    with TestClient(create_app(_settings(readyz_probe_upstreams=True), transport=upstream)) as client:
        response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json()["verified"] is True
    assert len(upstream.requests) == 2


def test_authenticated_health_reports_circuits_passively_and_never_probes() -> None:
    upstream = _Upstream({})
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.get("/health", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["pools"] == {"chat": {"circuit": "closed"}, "embedding+rerank": {"circuit": "closed"}}
    assert upstream.requests == []


# --- token metering, TTFT and inter-token latency --------------------------------


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error

    async def aclose(self) -> None:
        return None


def _sse(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


def test_non_streaming_usage_is_metered_per_tenant_and_missing_usage_is_counted() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": STUDENT_TEXT}}], "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ),
        ("POST", "/v1/embeddings"): lambda _: httpx.Response(200, json={"data": [{"embedding": [0.1]}]}),
    })
    prompt = {"tenant": KEY_ID, "route": "chat", "kind": "prompt"}
    completion = {"tenant": KEY_ID, "route": "chat", "kind": "completion"}
    before = (_sample("gateway_tokens_total", prompt), _sample("gateway_tokens_total", completion),
              _sample("gateway_unmetered_responses_total", {"route": "embedding"}))
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        assert client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": STUDENT_TEXT}]}).status_code == 200
        assert client.post("/v1/embeddings", headers=AUTH, json={"input": [STUDENT_TEXT]}).status_code == 200
    assert _sample("gateway_tokens_total", prompt) == before[0] + 11
    assert _sample("gateway_tokens_total", completion) == before[1] + 7
    assert _sample("gateway_unmetered_responses_total", {"route": "embedding"}) == before[2] + 1


def test_streaming_records_ttft_inter_token_gaps_and_final_usage() -> None:
    chunks = [
        _sse({"choices": [{"delta": {"role": "assistant"}}]}),
        _sse({"choices": [{"delta": {"content": "Myo"}}]}) + _sse({"choices": [{"delta": {"content": "card"}}]}),
        _sse({"choices": [{"delta": {"content": "itis"}}]}),
        _sse({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 3}}),
        b"data: [DONE]\n\n",
    ]
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_Stream(chunks),
        ),
    })
    ttft = {"pool": "chat", "priority": "interactive"}
    before = (
        _sample("gateway_time_to_first_token_seconds_count", ttft),
        _sample("gateway_inter_token_seconds_count", {"pool": "chat"}),
        _sample("gateway_tokens_total", {"tenant": KEY_ID, "route": "chat", "kind": "completion"}),
    )
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        response = client.post(
            "/v1/chat/completions", headers=AUTH,
            json={"messages": [{"role": "user", "content": STUDENT_TEXT}], "stream": True},
        )
    assert response.content == b"".join(chunks)  # relayed byte-for-byte
    assert _sample("gateway_time_to_first_token_seconds_count", ttft) == before[0] + 1
    assert _sample("gateway_inter_token_seconds_count", {"pool": "chat"}) == before[1] + 2
    assert _sample("gateway_tokens_total", {"tenant": KEY_ID, "route": "chat", "kind": "completion"}) == before[2] + 3


def test_a_mid_stream_transport_error_is_reported_to_the_pool_breaker() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            stream=_Stream([_sse({"choices": [{"delta": {"content": "x"}}]})], error=httpx.ReadError("cut")),
        ),
    })
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        with pytest.raises(httpx.ReadError):
            client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "q"}], "stream": True})
        failures = client.app.state.breakers["chat"].consecutive_failures
    assert failures == 1


# ``StreamMeter`` buffer bounding and ``TenantLabels`` bounding are unit tests of
# ``telemetry.py`` itself; they moved unchanged to the module's mirror,
# ``test_telemetry.py``, on 2026-10-06.


# --- every gateway series uses a closed label vocabulary ---------------------------

_POOL_LABEL = re.compile(r"^(none|(chat|embedding|hybrid|rerank)(\+(chat|embedding|hybrid|rerank))*)$")
_CLOSED = {
    "priority": {"interactive", "batch"},
    # Refusals are checked against ``REFUSAL_REASONS`` in production; the four
    # fallback reasons and the limit/kind values are literals at their call
    # sites, so the closed sets are spelled out here.
    "reason": set(telemetry.REFUSAL_REASONS) | {"circuit_open", "upstream_unreachable", "retry_deadline", "not_ready"},
    "state": set(telemetry.CIRCUIT_STATE_VALUE),
    "limit": {"capacity", "interactive_reserve", "batch_ceiling"},
    "kind": {"prompt", "completion"},
    "policy": set(ENABLED_FALLBACK_POLICIES),
    "route": {"chat", "embedding", "hybrid", "rerank", "unmatched", "/healthz", "/readyz", "/metrics", "/health",
              "/v1/models", "/v1/chat/completions", "/v1/embeddings", "/v1/rerank", "/v1/hybrid/embeddings"},
    "service": {"medmo-8b-fp8", "bge-m3", "bge-reranker-v2-m3", "bge-m3-hybrid-v1"},
    "charge": {"dispatch", "cold-start"},
}


def test_every_gateway_series_label_is_drawn_from_a_closed_vocabulary_and_no_student_text_appears() -> None:
    upstream = _Upstream({
        ("GET", "/readyz"): lambda _: httpx.Response(200, json={"status": "ready"}),
        ("GET", "/health"): lambda _: httpx.Response(200, json={"status": "ok"}),
        ("POST", "/v1/chat/completions"): lambda _: httpx.Response(
            200, json={"choices": [{"message": {"content": STUDENT_TEXT}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        ),
        ("POST", "/v1/embeddings"): lambda _: httpx.Response(200, json={"data": []}),
    })
    with TestClient(create_app(_settings(), transport=upstream)) as client:
        client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": STUDENT_TEXT}]})
        client.post("/v1/embeddings", headers={**AUTH, "X-RAG-Priority": "batch"}, json={"input": [STUDENT_TEXT]})
        client.get("/readyz?probe=upstream")
        exposition = client.get("/metrics").text

    assert STUDENT_TEXT not in exposition
    assert "example.invalid" not in exposition
    gateway_samples = [
        sample
        for metric in REGISTRY.collect() if metric.name.startswith("gateway_")
        for sample in metric.samples
    ]
    assert gateway_samples
    for sample in gateway_samples:
        for name, value in sample.labels.items():
            if name == "le":
                continue
            if name == "pool":
                assert _POOL_LABEL.fullmatch(value), (sample.name, value)
            elif name == "tenant":
                assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value), (sample.name, value)
            elif name == "status":
                assert re.fullmatch(r"(health_)?([1-5][0-9][0-9]|network_error)", value), (sample.name, value)
            else:
                assert name in _CLOSED, (sample.name, name)
                assert value in _CLOSED[name], (sample.name, name, value)
