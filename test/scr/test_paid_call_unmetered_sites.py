"""With no ledger configured, every paid dispatch site runs and is counted.

M4.12 (the owner's decision of 2026-10-12, «مفيش ledger في أي مكان»): the cost
ledger is opt-in.  With ``RAVEN_MODEL_COST_LEDGER_PATH`` unset the six
``paid_call_guard`` sites (CLAUDE.md section 2.2) let the call through
unmetered, and each call emits exactly one text-free ``paid_call`` event that
names its category and site, so the calls can be priced afterwards.  The
configured, fail-closed behaviour is proven in ``test_model_cost_ledger.py``
and ``test_paid_call_dispatch_sites.py``.

Every call here is answered by ``httpx.MockTransport`` in process, so nothing
reaches a network and nothing is spent.  The file is separate from the
fail-closed proofs because those forbid building any request at all, which a
mock transport cannot survive (CLAUDE.md section 5.5).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import httpx
import pytest

import scr.model_cost_ledger as ledger_module
import scr.stores.library.query_rewriter as query_rewriter_module
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
from scr.integrations.raven_chat_service import MedMoHttpChatClient, RavenChatServiceSettings
from scr.model_cost_ledger import LEDGER_PATH_ENV, PAID_CALL_SITES
from scr.observability import _safe_payload
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    HYBRID_DIMENSION,
    ModalBGEHybridEmbeddingProvider,
)
from scr.stores.library.query_rewriter import ModalMedMoQueryRewriter
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker


# Student-identifying text planted into every call below.  It must never reach
# a cost event, a log line or a metric label.
STUDENT_QUESTION = "Fatima Al-Masri asked about retinal detachment"
STUDENT_FILE_NAME = "ophtho-302-lecture.pdf"
PLANTED = (STUDENT_QUESTION, STUDENT_FILE_NAME, "Fatima", "Al-Masri", "ophtho-302", "retinal")


@pytest.fixture(autouse=True)
def _unconfigured_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The M4.12 production default: nothing configured, in an empty directory."""
    monkeypatch.delenv(LEDGER_PATH_ENV, raising=False)
    monkeypatch.chdir(tmp_path)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def cost_events(monkeypatch: pytest.MonkeyPatch):
    """Spy on the ledger's events and capture the real ``rag.metrics`` lines."""
    events: list[tuple[str, dict]] = []
    real = ledger_module.log_metric

    def spy(event: str, **fields: object) -> bool:
        events.append((event, dict(fields)))
        return real(event, **fields)

    monkeypatch.setattr(ledger_module, "log_metric", spy)
    handler = _Capture()
    metrics_logger = logging.getLogger("rag.metrics")
    metrics_logger.addHandler(handler)
    try:
        yield SimpleNamespace(events=events, lines=handler.messages)
    finally:
        metrics_logger.removeHandler(handler)


def _signed_settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


def _gateway_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "unused-in-signed-mode")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")


def _chat_settings() -> RavenChatServiceSettings:
    return RavenChatServiceSettings(
        site="raven.test",
        service_token="t" * 32,
        database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0",
        model_gateway_url="http://gateway.test",
        model_gateway_api_key="legacy-only-key",
        cursor_secret="c" * 32,
        max_new_tokens=512,
        request_timeout_seconds=1,
        connect_timeout_seconds=0.1,
        lock_lease_seconds=720,
    )


def _chat_client(handler: Callable[[httpx.Request], httpx.Response]) -> MedMoHttpChatClient:
    client = MedMoHttpChatClient(
        _chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    # Signing is local and outside the guard; stub it to isolate the guard.
    client._gateway_request = lambda **_: (  # type: ignore[method-assign]
        "http://gateway.test/v1/chat/completions", {"content-type": "application/json"}, b"{}"
    )
    return client


COMPLETION = {
    "model": "medmo-8b-fp8",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
}
COMPLETE_STREAM = (
    b'data: {"model":"medmo-8b-fp8","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
    b'data: {"usage":{"prompt_tokens":5,"completion_tokens":1,"total_tokens":6},"choices":[]}\n\n',
    b"data: [DONE]\n\n",
)


# ---------------------------------------------------------------------------
# One driver per site; each returns the number of requests the transport saw
# ---------------------------------------------------------------------------


def _drive_chat_completion(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []
    client = _chat_client(lambda request: seen.append(request) or httpx.Response(200, json=COMPLETION))

    async def scenario() -> None:
        try:
            answer = await client._completion(
                payload={"model": "medmo-8b-fp8", "max_tokens": 16,
                         "messages": [{"role": "user", "content": f"{STUDENT_QUESTION} {STUDENT_FILE_NAME}"}]},
                timeout_seconds=1, invocation=None, maximum_bytes=8_000,
            )
            assert answer.text == "ok"
        finally:
            await client.close()

    asyncio.run(scenario())
    return len(seen)


def _drive_chat_stream_completion(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(COMPLETE_STREAM))

    client = _chat_client(handler)
    deltas: list[str] = []

    async def on_delta(value: str) -> None:
        deltas.append(value)

    async def scenario() -> None:
        try:
            answer = await client._stream_completion(
                payload={"model": "medmo-8b-fp8", "stream": True, "max_tokens": 16,
                         "stream_options": {"include_usage": True},
                         "messages": [{"role": "user", "content": STUDENT_QUESTION}]},
                timeout_seconds=1, invocation=None, maximum_bytes=8_000, on_delta=on_delta,
            )
            assert answer.text == "ok"
        finally:
            await client.close()

    asyncio.run(scenario())
    assert "".join(deltas) == "ok"
    return len(seen)


def _drive_query_rewrite(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []
    monkeypatch.setattr(query_rewriter_module, "sign_service_request", lambda **_: {"signature": "safe"})
    monkeypatch.setattr(query_rewriter_module, "outbound_trace_headers", lambda: {})
    rewriter = ModalMedMoQueryRewriter(
        http_client=httpx.Client(transport=httpx.MockTransport(
            lambda request: seen.append(request) or httpx.Response(200, json={
                "model": "medmo-8b-fp8",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "standalone question"},
                             "finish_reason": "stop"}],
            })
        )),
        service_auth_settings=SimpleNamespace(mode="signed"),
        gateway_url="https://gateway.test",
        site="raven.localhost",
        model="medmo-8b-fp8",
        request_timeout_seconds=12,
    )
    try:
        result = rewriter.rewrite_with_result(
            question=STUDENT_QUESTION, prior_messages=(("user", STUDENT_FILE_NAME),)
        )
    finally:
        rewriter.close()
    assert result.text == "standalone question"
    return len(seen)


def _drive_dense_embedding(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []
    _gateway_environment(monkeypatch)
    http = httpx.Client(transport=httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(
            200, json={"data": [{"index": 0, "embedding": [0.25, -0.5]}]}
        )
    ))
    provider = ModalBGEEmbeddingProvider(http_client=http, service_auth_settings=_signed_settings())
    try:
        assert provider.embed_texts([STUDENT_QUESTION]) == [[0.25, -0.5]]
    finally:
        http.close()
    return len(seen)


def _drive_hybrid_embedding(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []
    payload = {
        "model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION,
        "data": [{"index": 0, "embedding": [0.25] * HYBRID_DIMENSION,
                  "sparse_embedding": {"indices": [3], "values": [0.5]}}],
    }
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(200, json=payload, request=request)
    ))
    provider = ModalBGEHybridEmbeddingProvider(http_client=client)
    provider.gateway_url = "https://gateway.example"
    provider._gateway_request = lambda _payload: (  # type: ignore[method-assign]
        json.dumps(_payload, separators=(",", ":")).encode(), {"content-type": "application/json"}
    )
    try:
        result = provider.embed_texts([STUDENT_QUESTION])
    finally:
        client.close()
    assert len(result) == 1 and len(result[0].dense) == HYBRID_DIMENSION
    return len(seen)


def _drive_rerank(monkeypatch: pytest.MonkeyPatch) -> int:
    seen: list[httpx.Request] = []
    _gateway_environment(monkeypatch)
    http = httpx.Client(transport=httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(
            200, json={"data": [{"index": 0, "relevance_score": 0.75}]}
        )
    ))
    provider = ModalBGEReranker(http_client=http, service_auth_settings=_signed_settings())
    try:
        assert provider.score(STUDENT_QUESTION, [STUDENT_FILE_NAME]) == [0.75]
    finally:
        http.close()
    return len(seen)


SITES = {
    # site label: (category, driver)
    "chat_completion": ("answer", _drive_chat_completion),
    "chat_stream_completion": ("answer", _drive_chat_stream_completion),
    "query_rewrite": ("auxiliary", _drive_query_rewrite),
    "dense_embedding": ("embedding", _drive_dense_embedding),
    "hybrid_embedding": ("embedding", _drive_hybrid_embedding),
    "rerank": ("rerank", _drive_rerank),
}


def test_the_drivers_cover_every_named_site() -> None:
    assert set(SITES) == PAID_CALL_SITES - {"unspecified"}


@pytest.mark.parametrize("site", sorted(SITES))
def test_without_a_ledger_each_site_dispatches_once_and_is_counted_unmetered(
    site: str, cost_events, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    category, drive = SITES[site]

    assert drive(monkeypatch) == 1, "the unmetered call must still be dispatched exactly once"

    paid = [fields for event, fields in cost_events.events if event == "paid_call"]
    assert paid == [{
        "paid_category": category,
        "paid_site": site,
        "ledger_mode": "unmetered",
        "provider": "gateway",
        "count": 1,
    }]
    # The real log line carries the same closed labels, unchanged by the policy.
    lines = [line for line in cost_events.lines if '"event":"paid_call"' in line]
    assert len(lines) == 1
    rendered = json.loads(lines[0].split(" ", 1)[1])
    assert {key: rendered[key] for key in paid[0]} == paid[0]
    safe = _safe_payload("paid_call", dict(paid[0]))
    assert safe["event"] == "paid_call"
    assert {key: safe[key] for key in paid[0]} == paid[0]
    # Nothing was reserved, so nothing was written: no envelope, state or lock.
    assert list(tmp_path.rglob("*.state.json")) == [] and list(tmp_path.rglob("*.lock")) == []


@pytest.mark.parametrize("site", sorted(SITES))
def test_no_unmetered_cost_event_or_log_line_carries_student_text(
    site: str, cost_events, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The planted question and file name reach the gateway, never the cost log."""
    _category, drive = SITES[site]
    drive(monkeypatch)

    assert cost_events.events and cost_events.lines
    rendered_events = json.dumps(
        [[event, _safe_payload(event, dict(fields))] for event, fields in cost_events.events], sort_keys=True
    )
    for secret in PLANTED:
        assert secret not in rendered_events
        for line in cost_events.lines:
            assert secret not in line
    for _event, fields in cost_events.events:
        assert "[redacted]" not in set(map(str, _safe_payload(_event, dict(fields)).values()))
