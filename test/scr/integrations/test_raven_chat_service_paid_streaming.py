"""Exactly-once paid reconciliation on the Raven streaming answer path.

The streaming dispatch is the hardest site to guard: the reservation has to be
committed before the first byte leaves, and the completion, client-disconnect
and mid-stream-error paths must each settle it exactly once — never twice, and
never not at all.

These tests drive the real client against ``httpx.MockTransport``, so they are
offline, but they use a *real* throwaway ledger file: the assertions are made
against what the guard actually wrote to disk.  They live in their own file
because the fail-closed proofs next door replace ``httpx`` ``send`` with a
failure, which a mock transport cannot survive.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
from pathlib import Path

import httpx
import pytest

from scr.integrations.raven_chat_service import (
    MedMoHttpChatClient,
    ModelUnavailableError,
    RavenChatServiceSettings,
)
from scr.model_cost_ledger import LEDGER_PATH_ENV, PaidCallRefused
from test.scr.test_model_cost_ledger import approved_test_envelope


ANSWER_RATE_MICRO_USD = 1_000
STUDENT_QUESTION = "Fatima Al-Masri asked about retinal detachment in ophtho-302.pdf"


@pytest.fixture
def ledger_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway, explicitly approved allocation for one or two streams.

    This is a per-file fixture on purpose.  A global autouse ledger in the
    shared ``conftest`` would silently permit paid dispatch for the whole
    suite, which is exactly the false confidence the guard exists to prevent.
    """
    envelope = approved_test_envelope(
        tmp_path / "cost-ledger",
        limits={"answer": 2, "auxiliary": 0, "embedding": 0, "rerank": 0},
        rates={"answer": ANSWER_RATE_MICRO_USD, "auxiliary": 1, "embedding": 1, "rerank": 1},
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))
    return envelope


def _rows(path: Path) -> list[dict]:
    state = Path(str(path) + ".state.json")
    if not state.exists():
        return []
    return json.loads(state.read_text(encoding="utf-8"))["reservations"]


def _settings() -> RavenChatServiceSettings:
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


class _BytesStream(httpx.AsyncByteStream):
    """An SSE byte stream that can block after its first chunk."""

    def __init__(self, chunks: tuple[bytes, ...], *, wait_after_first: bool = False) -> None:
        self._chunks = chunks
        self._wait_after_first = wait_after_first
        self.closed = False
        self._block = asyncio.Event()

    async def __aiter__(self):
        for index, chunk in enumerate(self._chunks):
            yield chunk
            if index == 0 and self._wait_after_first:
                await self._block.wait()

    async def aclose(self) -> None:
        self.closed = True
        self._block.set()


def _client(stream: httpx.AsyncByteStream, *, on_dispatch=None) -> MedMoHttpChatClient:
    def handler(_request: httpx.Request) -> httpx.Response:
        if on_dispatch is not None:
            on_dispatch()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    client = MedMoHttpChatClient(
        _settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    # Signing is local and issues no network call; it is deliberately outside
    # the reservation, so it is stubbed here to isolate the budget behaviour.
    client._gateway_request = lambda **_: (  # type: ignore[method-assign]
        "http://gateway.test/v1/chat/completions", {"content-type": "application/json"}, b"{}"
    )
    return client


def _payload() -> dict[str, object]:
    return {
        "model": "medmo-8b-fp8",
        "stream": True,
        "max_tokens": 64,
        "stream_options": {"include_usage": True},
        "messages": [{"role": "user", "content": STUDENT_QUESTION}],
    }


COMPLETE_STREAM = (
    b'data: {"model":"medmo-8b-fp8","choices":[{"index":0,"delta":{"content":"retinal"}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":" detachment"},"finish_reason":"stop"}]}\n\n',
    b'data: {"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7},"choices":[]}\n\n',
    b"data: [DONE]\n\n",
)


def _settled(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["state"] == "settled"]


# ---------------------------------------------------------------------------
# Ordering: committed before the first byte
# ---------------------------------------------------------------------------


def test_the_reservation_is_committed_before_the_first_byte_is_dispatched(ledger_path: Path) -> None:
    """The dispatch must find its own row already durable and reserved."""
    observed: list[list[dict]] = []

    async def scenario() -> None:
        stream = _BytesStream(COMPLETE_STREAM)
        client = _client(stream, on_dispatch=lambda: observed.append(_rows(ledger_path)))
        try:
            answer = await client._stream_completion(
                payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                on_delta=_collect([]),
            )
        finally:
            await client.close()
        assert answer.text == "retinal detachment"

    asyncio.run(scenario())

    assert len(observed) == 1
    at_dispatch = observed[0]
    assert len(at_dispatch) == 1
    assert at_dispatch[0]["state"] == "reserved"
    assert at_dispatch[0]["outcome"] == "pending"
    assert at_dispatch[0]["category"] == "answer"
    assert at_dispatch[0]["committed_micro_usd"] == ANSWER_RATE_MICRO_USD


def _collect(sink: list[str]):
    async def on_delta(value: str) -> None:
        sink.append(value)

    return on_delta


# ---------------------------------------------------------------------------
# Exactly once: completion, disconnect, exception
# ---------------------------------------------------------------------------


def test_a_completed_stream_reconciles_exactly_once_as_success(ledger_path: Path) -> None:
    received: list[str] = []

    async def scenario() -> None:
        client = _client(_BytesStream(COMPLETE_STREAM))
        try:
            answer = await client._stream_completion(
                payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                on_delta=_collect(received),
            )
        finally:
            await client.close()
        assert answer.text == "retinal detachment"
        assert answer.finish_reason == "stop"

    asyncio.run(scenario())

    rows = _rows(ledger_path)
    assert received == ["retinal", " detachment"]
    assert len(rows) == 1
    assert _settled(rows) == rows
    assert rows[0]["outcome"] == "success"
    assert rows[0]["units"] == 1
    # One stream is one gateway call: tokens are not metered by this ledger.
    assert rows[0]["committed_micro_usd"] == ANSWER_RATE_MICRO_USD


def test_a_client_disconnect_mid_stream_reconciles_exactly_once(ledger_path: Path) -> None:
    """A cancelled consumer settles the already-committed reservation once."""
    first_delta = asyncio.Event()

    async def scenario() -> None:
        stream = _BytesStream(
            (b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',),
            wait_after_first=True,
        )
        client = _client(stream)

        async def on_delta(_value: str) -> None:
            first_delta.set()

        task = asyncio.create_task(
            client._stream_completion(
                payload=_payload(), timeout_seconds=5, invocation=None, maximum_bytes=60_000,
                on_delta=on_delta,
            )
        )
        await asyncio.wait_for(first_delta.wait(), timeout=1)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await client.close()
        assert stream.closed is True

    asyncio.run(scenario())

    rows = _rows(ledger_path)
    assert len(rows) == 1
    assert _settled(rows) == rows
    assert rows[0]["outcome"] == "failure"
    # The commitment stands: a disconnect after dispatch is never refunded.
    assert rows[0]["committed_micro_usd"] == ANSWER_RATE_MICRO_USD


def test_a_consumer_exception_mid_stream_reconciles_exactly_once(ledger_path: Path) -> None:
    async def scenario() -> None:
        stream = _BytesStream(
            (b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',),
        )
        client = _client(stream)

        async def on_delta(_value: str) -> None:
            raise RuntimeError("consumer closed the reply")

        try:
            with pytest.raises(ModelUnavailableError, match="interrupted"):
                await client._stream_completion(
                    payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=on_delta,
                )
        finally:
            await client.close()

    asyncio.run(scenario())

    rows = _rows(ledger_path)
    assert len(rows) == 1
    assert _settled(rows) == rows
    assert rows[0]["outcome"] == "failure"
    assert rows[0]["committed_micro_usd"] == ANSWER_RATE_MICRO_USD


def test_a_protocol_error_mid_stream_reconciles_exactly_once(ledger_path: Path) -> None:
    """An invalid provider stream is still a dispatched, charged call."""

    async def scenario() -> None:
        stream = _BytesStream((
            b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',
            b"data: {not json}\n\n",
        ))
        client = _client(stream)
        try:
            with pytest.raises(ModelUnavailableError, match="invalid stream"):
                await client._stream_completion(
                    payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=_collect([]),
                )
        finally:
            await client.close()

    asyncio.run(scenario())

    rows = _rows(ledger_path)
    assert len(rows) == 1
    assert _settled(rows) == rows
    assert rows[0]["outcome"] == "failure"


def test_an_exhausted_answer_budget_refuses_the_next_stream_without_dispatch(
    ledger_path: Path,
) -> None:
    """Two approved streams, then a refusal with no third dispatch."""
    dispatches: list[int] = []

    async def scenario() -> None:
        for _ in range(2):
            client = _client(_BytesStream(COMPLETE_STREAM), on_dispatch=lambda: dispatches.append(1))
            try:
                await client._stream_completion(
                    payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=_collect([]),
                )
            finally:
                await client.close()

        client = _client(
            _BytesStream(COMPLETE_STREAM),
            on_dispatch=lambda: pytest.fail("an exhausted budget must not dispatch"),
        )
        try:
            with pytest.raises(PaidCallRefused) as refusal:
                await client._stream_completion(
                    payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=lambda _value: pytest.fail("no delta after a refusal"),
                )
            assert refusal.value.code == "ledger_category_exhausted"
            assert refusal.value.http_status == 503
        finally:
            await client.close()

    asyncio.run(scenario())

    assert dispatches == [1, 1]
    rows = _rows(ledger_path)
    assert len(rows) == 2
    assert _settled(rows) == rows
    assert {row["outcome"] for row in rows} == {"success"}


def test_the_streaming_ledger_rows_carry_no_student_text(ledger_path: Path) -> None:
    """The planted question is in the prompt and in nothing the ledger wrote."""

    async def scenario() -> None:
        client = _client(_BytesStream(COMPLETE_STREAM))
        try:
            await client._stream_completion(
                payload=_payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                on_delta=_collect([]),
            )
        finally:
            await client.close()

    asyncio.run(scenario())

    for candidate in ledger_path.parent.iterdir():
        content = candidate.read_bytes().decode("utf-8", "replace")
        for secret in (STUDENT_QUESTION, "Fatima", "ophtho-302", "retinal"):
            assert secret not in content
        assert "ophtho-302" not in candidate.name
