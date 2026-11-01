"""Exercise the real provider boundary with local transports and synthetic data."""
import asyncio
import json
from uuid import UUID

import httpx
import pytest

from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_chat_service import (
    MedMoHttpChatClient,
    ModelUnavailableError,
    RavenChatServiceSettings,
    _with_actual_request_snapshot,
)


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


class Recorder:
    def __init__(self):
        self.starts = []
        self.finishes = []

    async def start(self, invocation):
        self.starts.append(invocation)
        return True

    async def finish(self, invocation, result):
        self.finishes.append(result)
        return True


def invocation():
    return ModelInvocation(run_id=UUID(int=1), chat_id=UUID(int=2), kind="answer",
                           configured_model="rag-query-medmo", owner=object())


def payload():
    return {"model": "rag-query-medmo", "max_tokens": 64,
            "messages": [{"role": "user", "content": "SYNTHETIC_QUESTION_CANARY"}]}


def client_for(response, recorder):
    client = MedMoHttpChatClient(_settings(), model_run_recorder=recorder,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)))
    client._gateway_request = lambda **kwargs: ("http://gateway.test/v1/chat/completions", {}, b"{}")
    return client


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_nonstream_raw_is_decoded_content_before_postprocessing(finish):
    raw = '  {"answer": "ألف\\nB"} \n'
    recorder = Recorder()
    client = client_for(httpx.Response(200, json={"choices": [{"message": {"content": raw},
                                                               "finish_reason": finish}]}), recorder)
    async def run():
        try:
            await client._completion(payload=payload(), timeout_seconds=1, invocation=invocation(), maximum_bytes=60000)
        finally:
            await client.close()
    asyncio.run(run())
    assert len(recorder.finishes) == 1
    assert recorder.finishes[0].raw_completion == raw
    assert raw not in repr(recorder.finishes[0])
    assert recorder.starts[0].prompt_snapshot_complete is True


def test_stream_preserves_delta_order_and_whitespace():
    chunks = ("  {", '"answer":', '"A"} \n')
    wire = [b"data: " + json.dumps({"choices": [{"delta": {"content": part}}]}).encode() + b"\n\n"
            for part in chunks]
    wire += [b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n', b"data: [DONE]\n\n"]
    recorder, deltas = Recorder(), []
    client = client_for(httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=_BytesStream(tuple(wire))), recorder)
    async def delta(value):
        deltas.append(value)
    async def run():
        try:
            await client._stream_completion(payload=payload(), timeout_seconds=1, invocation=invocation(),
                                            maximum_bytes=60000, on_delta=delta)
        finally:
            await client.close()
    asyncio.run(run())
    assert tuple(deltas) == chunks
    assert recorder.finishes[0].raw_completion == "".join(chunks)


@pytest.mark.parametrize("wire", [
    (b'data: {"choices":[{"delta":{"content":"INCOMPLETE_CANARY"}}]}\n\n',),
    (b"data: invalid-json\n\n", b"data: [DONE]\n\n"),
])
def test_failed_stream_never_claims_a_raw_completion(wire):
    recorder = Recorder()
    client = client_for(httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      stream=_BytesStream(wire)), recorder)
    async def delta(value):
        pass
    async def run():
        try:
            with pytest.raises(ModelUnavailableError):
                await client._stream_completion(payload=payload(), timeout_seconds=1, invocation=invocation(),
                                                maximum_bytes=60000, on_delta=delta)
        finally:
            await client.close()
    asyncio.run(run())
    assert recorder.finishes
    assert all(result.raw_completion is None for result in recorder.finishes)


@pytest.mark.parametrize("invalid", [
    {}, {"messages": []}, {"messages": [{"role": "user", "content": ""}]},
    {"messages": [{"role": "user", "content": "x" * 65536}]},
])
def test_snapshot_never_reuses_previous_request_on_capture_failure(invalid):
    valid = _with_actual_request_snapshot(invocation(), payload())
    assert valid.prompt_snapshot_complete
    request = {**payload(), **invalid} if invalid else {}
    latest = _with_actual_request_snapshot(valid, request)
    assert latest.prompt_snapshot_complete is False
    assert not latest.prompt_messages
    # Empty messages are a captured empty request, not a previous request's controls.
    if request.get("messages") != []:
        assert latest.request_parameters is None


def test_no_invocation_does_not_emit_telemetry():
    recorder = Recorder()
    client = client_for(httpx.Response(200, json={"choices": [{"message": {"content": "RAW_CANARY"},
                                                               "finish_reason": "stop"}]}), recorder)
    async def run():
        try:
            await client._completion(payload=payload(), timeout_seconds=1, invocation=None, maximum_bytes=60000)
        finally:
            await client.close()
    asyncio.run(run())
    assert recorder.starts == recorder.finishes == []
