"""Signed, bounded query-rewrite transport contracts."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from scr.model_cost_ledger import LEDGER_PATH_ENV
from scr.stores.library.query_rewriter import ModalMedMoQueryRewriter
from test.scr.test_model_cost_ledger import approved_test_envelope


@pytest.fixture(autouse=True)
def _reserved_paid_call_budget(tmp_path_factory, monkeypatch) -> None:
    """Every paid dispatch below must reserve from a real ledger first.

    The paid-call cost guard fails closed, so these offline transport tests
    have to supply an explicitly approved allocation of their own.  The ledger
    file is a throwaway under ``tmp_path``; the requests themselves still go to
    a ``MockTransport``, so no real spend is involved.  This is deliberately a
    per-file fixture: a global autouse ledger in the shared ``conftest`` would
    silently permit paid dispatch for the whole suite.
    """
    envelope = approved_test_envelope(
        tmp_path_factory.mktemp("paid-call-ledger"),
        limits={"answer": 200, "auxiliary": 50, "embedding": 5_000, "rerank": 2_000},
        rates={"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))


def _rewriter(handler, monkeypatch: pytest.MonkeyPatch) -> ModalMedMoQueryRewriter:
    import scr.stores.library.query_rewriter as module

    signed: list[dict[str, object]] = []

    def _sign(**kwargs):
        signed.append(kwargs)
        return {"signature": "safe"}

    monkeypatch.setattr(module, "sign_service_request", _sign)
    monkeypatch.setattr(module, "outbound_trace_headers", lambda: {"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
    rewriter = ModalMedMoQueryRewriter(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        service_auth_settings=SimpleNamespace(mode="signed"),
        gateway_url="https://gateway.test",
        site="raven.localhost",
        model="medmo-8b-fp8",
        request_timeout_seconds=12,
    )
    rewriter._test_signed = signed  # type: ignore[attr-defined]
    return rewriter


def test_rewriter_posts_a_single_signed_nonstreaming_low_temperature_request(monkeypatch: pytest.MonkeyPatch) -> None:
    received: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        received["url"] = str(request.url)
        received["headers"] = dict(request.headers)
        received["json"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "medmo-8b-fp8",
                "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
                "choices": [{"finish_reason": "stop", "message": {"content": "myopia causes"}}],
            },
        )

    rewriter = _rewriter(handler, monkeypatch)
    rewritten = rewriter.rewrite(
        question="What causes this?",
        prior_messages=(("user", "I have myopia."), ("assistant", "We discussed refraction.")),
    )

    assert rewritten == "myopia causes"
    assert received["url"] == "https://gateway.test/v1/chat/completions"
    body = received["json"]
    assert isinstance(body, dict)
    assert body["model"] == "medmo-8b-fp8"
    assert body["max_tokens"] == 256
    assert body["temperature"] == 0
    assert body["stream"] is False
    assert body["messages"][0]["role"] == "system"
    assert "Do not answer" in body["messages"][0]["content"]
    assert rewriter._test_signed[0]["method"] == "POST"  # type: ignore[attr-defined]
    assert rewriter._test_signed[0]["owner_user_id"] is None  # type: ignore[attr-defined]
    assert rewriter._test_signed[0]["channel_id"] is None  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text="upstream detail must not escape"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}),
        httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "x" * 2_001}}]}),
        httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}),
    ],
)
def test_rewriter_rejects_transport_or_malformed_content_without_exposing_response_details(
    response: httpx.Response, monkeypatch: pytest.MonkeyPatch
) -> None:
    rewriter = _rewriter(lambda _request: response, monkeypatch)

    with pytest.raises(RuntimeError) as error:
        rewriter.rewrite(question="question", prior_messages=())

    assert "upstream detail" not in str(error.value)


def test_rewriter_configuration_signs_but_never_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatched = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal dispatched
        dispatched = True
        return httpx.Response(200)

    rewriter = _rewriter(handler, monkeypatch)
    rewriter.validate_configuration()

    assert dispatched is False
    assert len(rewriter._test_signed) == 1  # type: ignore[attr-defined]


def test_rewriter_rejects_out_of_range_timeout() -> None:
    with pytest.raises(ValueError, match="between 1 and 30"):
        ModalMedMoQueryRewriter(gateway_url="https://gateway.test", request_timeout_seconds=31)


def test_rewriter_metrics_keep_the_query_and_history_out_of_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.stores.library.query_rewriter as module

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(module, "log_metric", lambda event, **fields: emitted.append((event, fields)))
    rewriter = _rewriter(
        lambda _request: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "retina function"}}]}),
        monkeypatch,
    )
    marker = "PRIVATE_SOURCE_AND_PROMPT_CANARY"
    assert rewriter.rewrite(question=marker, prior_messages=(("user", marker),)) == "retina function"

    rendered = repr(emitted)
    assert marker not in rendered
    assert emitted[0] == ("stage_begin", {"stage": "query_rewrite", "provider": "medmo"})
    assert emitted[-1][0] == "stage_end"
    assert emitted[-1][1]["stage"] == "query_rewrite"


def test_rewriter_rejects_unbounded_question_or_history_before_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    rewriter = _rewriter(handler, monkeypatch)
    with pytest.raises(ValueError, match="question"):
        rewriter.rewrite(question="x" * 2_001, prior_messages=())
    with pytest.raises(ValueError, match="history is too large"):
        rewriter.rewrite(question="question", prior_messages=(("user", "م" * 7_000),))
    assert calls == 0
