"""Fail-closed proofs for the paid dispatch sites outside the model providers.

Since M4.12 (the owner's decision of 2026-10-12, «مفيش ledger في أي مكان») the
ledger is opt-in: with nothing configured these sites dispatch unmetered and
are only counted (``test_paid_call_unmetered_sites.py`` proves that for all six
sites).  What this file proves is the configured case: a ledger that is set but
cannot be honoured -- here an expired envelope, the live state of every
allocation this project ever approved -- still refuses before a request is
built.  The last test pins that all six sites keep calling the guard with
their own site label, so setting the variable restores enforcement everywhere.

``scr/model_cost_ledger.py`` is proven in its own mirror.  This file proves the
three live *call sites* that P0.8 could not reach: the search-path query
rewrite (``scr/stores/library/query_rewriter.py``, auxiliary) and the Raven chat
service's non-stream and streaming gateway calls
(``scr/integrations/raven_chat_service.py`` ``MedMoHttpChatClient._completion``
and ``._stream_completion``, answer).

A fourth site, the legacy non-stream answer client
``scr/stores/llm/medmo_modal_client.py``, was proven here until 2026-10-06, when
it was deleted with the legacy RAG controller path -- the only code that ever
constructed it.  Its tests were removed with it rather than left asserting a
site that no longer exists.  The live answer path dispatches only through
``MedMoHttpChatClient``, whose two guarded calls are Sites 2a and 2b below.

Every test here is offline by construction.  An autouse fixture turns any
outbound HTTP — and even *building* a request — into a failure, so a guard that
refused but then dispatched anyway, or a dispatch that slipped past the guard,
fails loudly instead of passing quietly.  These tests are kept out of the
module mirrors on purpose: those files drive their clients through
``httpx.MockTransport``, which a blanket ``send`` fixture would break.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import scr.integrations.raven_chat_service as raven_chat_service
import scr.stores.library.query_rewriter as query_rewriter_module
from scr.integrations.raven_chat_service import MedMoHttpChatClient, RavenChatServiceSettings
from scr.model_cost_ledger import LEDGER_PATH_ENV, PAID_CALL_SITES, PaidCallRefused
from scr.observability import _safe_payload
from scr.stores.library.query_rewriter import ModalMedMoQueryRewriter
from test.scr.test_model_cost_ledger import approved_test_envelope


# Student-identifying text planted into every call below.  It must never reach
# a cost event, a log line or a metric label.
STUDENT_QUESTION = "Fatima Al-Masri asked about retinal detachment"
STUDENT_FILE_NAME = "ophtho-302-lecture.pdf"
STUDENT_USER_ID = "student-7781@university.invalid"
PLANTED = (STUDENT_QUESTION, STUDENT_FILE_NAME, STUDENT_USER_ID, "Fatima", "ophtho-302")


@pytest.fixture(autouse=True)
def _no_outbound_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No paid request may be sent — or even built — in this file."""
    for client in (httpx.Client, httpx.AsyncClient):
        monkeypatch.setattr(
            client, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
        )
        monkeypatch.setattr(
            client,
            "build_request",
            lambda *args, **kwargs: pytest.fail("a refused paid call must not build a request"),
        )


@pytest.fixture(autouse=True)
def _expired_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A configured ledger whose approved window has closed.

    Unconfigured is no longer a refusal (M4.12); a configured ledger that cannot
    be honoured is, and an expired window is the realistic way that happens.
    """
    now = datetime.now(timezone.utc)
    envelope = approved_test_envelope(
        tmp_path / "expired-ledger",
        starts_at=(now - timedelta(hours=2)).isoformat(),
        expires_at=(now - timedelta(minutes=1)).isoformat(),
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))


def _refuse_reservations(module, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if the module reserves budget at all."""
    monkeypatch.setattr(
        module,
        "paid_call_guard",
        lambda *args, **kwargs: pytest.fail("this path issues no network call and must not reserve"),
    )


# ---------------------------------------------------------------------------
# Site 1: the search-path query rewrite (auxiliary)
# ---------------------------------------------------------------------------


def _rewriter(monkeypatch: pytest.MonkeyPatch) -> ModalMedMoQueryRewriter:
    monkeypatch.setattr(query_rewriter_module, "sign_service_request", lambda **_: {"signature": "safe"})
    monkeypatch.setattr(query_rewriter_module, "outbound_trace_headers", lambda: {})
    return ModalMedMoQueryRewriter(
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda _request: pytest.fail("no rewrite may be dispatched"))
        ),
        service_auth_settings=SimpleNamespace(mode="signed"),
        gateway_url="https://gateway.test",
        site="raven.localhost",
        model="medmo-8b-fp8",
        request_timeout_seconds=12,
    )


def test_search_path_query_rewrite_refuses_with_an_expired_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A student search must not spend through the rewriter past a closed window."""
    rewriter = _rewriter(monkeypatch)
    try:
        with pytest.raises(PaidCallRefused) as refusal:
            rewriter.rewrite_with_result(
                question=STUDENT_QUESTION, prior_messages=(("user", STUDENT_FILE_NAME),)
            )
    finally:
        rewriter.close()
    assert refusal.value.code == "ledger_expired"
    assert refusal.value.http_status == 503


def test_query_rewrite_signing_and_rejected_input_reserve_no_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local signing and an empty or oversized input cost nothing."""
    rewriter = _rewriter(monkeypatch)
    _refuse_reservations(query_rewriter_module, monkeypatch)
    try:
        # Local transport/auth validation issues no network call.
        rewriter.validate_configuration()
        for question, history in (
            ("   ", ()),
            ("", ()),
            (STUDENT_QUESTION, tuple(("user", "x") for _ in range(21))),
        ):
            with pytest.raises(ValueError):
                rewriter.rewrite_with_result(question=question, prior_messages=history)
    finally:
        rewriter.close()


# ---------------------------------------------------------------------------
# Sites 2a and 2b: the Raven chat service, non-stream and streaming (answer)
# ---------------------------------------------------------------------------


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


def _chat_client() -> MedMoHttpChatClient:
    client = MedMoHttpChatClient(
        _chat_settings(),
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: pytest.fail("no gateway call may be dispatched"))
        ),
    )
    # Signing is local and is deliberately outside the reservation; stub it so
    # the refusal under test is the budget one and not a signing failure.
    client._gateway_request = lambda **_: (  # type: ignore[method-assign]
        "http://gateway.test/v1/chat/completions", {"content-type": "application/json"}, b"{}"
    )
    return client


def _chat_payload(*, stream: bool = False) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": "medmo-8b-fp8",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": f"{STUDENT_QUESTION} in {STUDENT_FILE_NAME}"}],
    }
    if stream:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    return payload


def test_chat_service_nonstream_completion_refuses_with_an_expired_ledger() -> None:
    async def scenario() -> None:
        client = _chat_client()
        try:
            with pytest.raises(PaidCallRefused) as refusal:
                await client._completion(
                    payload=_chat_payload(), timeout_seconds=1, invocation=None, maximum_bytes=8_000
                )
            assert refusal.value.code == "ledger_expired"
            assert refusal.value.http_status == 503
        finally:
            await client.close()

    asyncio.run(scenario())


def test_chat_service_stream_refuses_before_the_first_byte_and_emits_no_delta() -> None:
    async def scenario() -> None:
        client = _chat_client()

        async def on_delta(_value: str) -> None:
            pytest.fail("a refused stream must never reach the consumer")

        try:
            with pytest.raises(PaidCallRefused) as refusal:
                await client._stream_completion(
                    payload=_chat_payload(stream=True),
                    timeout_seconds=1,
                    invocation=None,
                    maximum_bytes=8_000,
                    on_delta=on_delta,
                )
            assert refusal.value.code == "ledger_expired"
            assert refusal.value.http_status == 503
        finally:
            await client.close()

    asyncio.run(scenario())


def test_chat_service_releases_its_admission_slot_after_a_refusal() -> None:
    """A refusal must not leak the in-flight slot and wedge the service."""

    async def scenario() -> None:
        client = _chat_client()
        try:
            for _ in range(3):
                with pytest.raises(PaidCallRefused):
                    await client._completion(
                        payload=_chat_payload(), timeout_seconds=1, invocation=None, maximum_bytes=8_000
                    )
            assert client._slots._value == client._settings.max_inflight
        finally:
            await client.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Student data
# ---------------------------------------------------------------------------


def test_no_cost_event_or_log_line_from_these_sites_can_carry_student_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing a paid call is observable; the student behind it is not."""
    emitted: list[tuple[str, dict]] = []
    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    def recorder(event: str, **fields: object) -> bool:
        emitted.append((event, dict(fields)))
        return True

    for module in (query_rewriter_module, raven_chat_service):
        monkeypatch.setattr(module, "log_metric", recorder)
    import scr.model_cost_ledger as ledger_module

    monkeypatch.setattr(ledger_module, "log_metric", recorder)

    handler = _Capture()
    metrics_logger = logging.getLogger("rag.metrics")
    metrics_logger.addHandler(handler)
    try:
        rewriter = _rewriter(monkeypatch)
        try:
            with pytest.raises(PaidCallRefused):
                rewriter.rewrite_with_result(
                    question=STUDENT_QUESTION, prior_messages=(("user", STUDENT_FILE_NAME),)
                )
        finally:
            rewriter.close()

        async def chat() -> None:
            client = _chat_client()
            try:
                with pytest.raises(PaidCallRefused):
                    await client._completion(
                        payload=_chat_payload(), timeout_seconds=1, invocation=None, maximum_bytes=8_000
                    )
                with pytest.raises(PaidCallRefused):
                    await client._stream_completion(
                        payload=_chat_payload(stream=True),
                        timeout_seconds=1,
                        invocation=None,
                        maximum_bytes=8_000,
                        on_delta=lambda _value: pytest.fail("no delta"),
                    )
            finally:
                await client.close()

        asyncio.run(chat())
    finally:
        metrics_logger.removeHandler(handler)

    # All three sites reported a refusal, and none of them is a free-text label.
    assert emitted
    rendered = json.dumps(
        [[event, _safe_payload(event, dict(fields))] for event, fields in emitted], sort_keys=True
    )
    for secret in PLANTED:
        assert secret not in rendered
        for message in records:
            assert secret not in message
    # The only error codes that reach a metric come from the closed vocabulary.
    codes = {fields["error_code"] for _event, fields in emitted if "error_code" in fields}
    assert codes
    assert codes <= ledger_module.REFUSAL_CODES | {"PaidCallRefused"}
    # A refused call is never counted as a paid call.
    assert not any(event == "paid_call" for event, _fields in emitted)


# ---------------------------------------------------------------------------
# All six sites keep the guard (CLAUDE.md section 2.2), each with its label
# ---------------------------------------------------------------------------


_SITE_FILES = {
    "scr/integrations/raven_chat_service.py": {
        ("_completion", "chat_completion"),
        ("_stream_completion", "chat_stream_completion"),
    },
    "scr/stores/library/query_rewriter.py": {("rewrite_with_result", "query_rewrite")},
    "scr/stores/embeddings/providers/ModalBGEEmbeddingProvider.py": {("embed_texts", "dense_embedding")},
    "scr/stores/embeddings/providers/ModalBGEHybridEmbeddingProvider.py": {("embed_texts_with_provenance", "hybrid_embedding")},
    "scr/stores/rerankers/providers/modal_bge_reranker.py": {("score_with_provenance", "rerank")},
}


def _guard_calls(path: Path) -> set[tuple[str, str]]:
    """``(enclosing function, site label)`` for every ``paid_call_guard`` call."""
    found: set[tuple[str, str]] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "paid_call_guard":
                labels = [kw.value.value for kw in node.keywords
                          if kw.arg == "site" and isinstance(kw.value, ast.Constant)]
                found.add((function.name, labels[0] if labels else "<none>"))
    return found


def test_all_six_paid_dispatch_sites_still_call_the_guard_with_their_own_label() -> None:
    """Enforcement is one environment variable away, at every site.

    M4.12 made the ledger opt-in but removed no guard: each site still enters
    ``paid_call_guard`` before it dispatches, so configuring
    ``RAVEN_MODEL_COST_LEDGER_PATH`` restores every cap.  Each site also names
    itself, so an unmetered call is counted per site.
    """
    root = Path(__file__).resolve().parents[2]
    observed = {path: _guard_calls(root / path) for path in _SITE_FILES}
    assert observed == _SITE_FILES
    labels = {label for sites in observed.values() for _function, label in sites}
    assert labels == PAID_CALL_SITES - {"unspecified"}
    # No other application module dispatches through the guard.
    others = {
        str(path.relative_to(root))
        for path in (root / "scr").rglob("*.py")
        if "paid_call_guard(" in path.read_text(encoding="utf-8")
    } - set(_SITE_FILES) - {"scr/model_cost_ledger.py"}
    assert others == set()
