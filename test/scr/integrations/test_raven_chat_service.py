from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import scr.integrations.raven_chat_service as raven_chat_service
from scr.observability import correlation_context, start_observability_span
from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_chat_service import (
    GatewayAdmissionRejected,
    MedMoHttpChatClient,
    ModelOutputIncompleteError,
    ModelUnavailableError,
    _SSEEventDecoder,
    RavenChatServiceSettings,
    RavenJobAccepted,
    RavenJobStatusResponse,
    raven_router,
    build_summary_prompt,
    is_usable_summary,
    select_summary_records,
    summary_chunk_count,
)
from scr.stores.access.backend_client import ChatMessage
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
    verify_http_request,
)


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _chat_settings() -> RavenChatServiceSettings:
    return RavenChatServiceSettings(
        site="raven.localhost",
        service_token="t" * 32,
        database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0",
        model_gateway_url="http://gateway.internal:8000",
        model_gateway_api_key="legacy-only-key",
        cursor_secret="c" * 32,
    )


def test_signed_gateway_request_uses_one_exact_utf8_json_body() -> None:
    key = ServiceKey(
        key_id="api-gateway-a",
        purpose=ServicePurpose.GATEWAY,
        site="raven.localhost",
        secret=b"g" * 32,
    )
    sender = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    receiver = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="gateway.internal:8000",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    client = MedMoHttpChatClient(_chat_settings(), service_auth_settings=sender)
    try:
        target, headers, body = client._gateway_request(
            payload={"model": "medmo", "messages": [{"role": "user", "content": "مرحبا"}], "max_tokens": 16},
            invocation=None,
        )
        assert target == "http://gateway.internal:8000/v1/chat/completions"
        assert body == b'{"model":"medmo","messages":[{"role":"user","content":"\xd9\x85\xd8\xb1\xd8\xad\xd8\xa8\xd8\xa7"}],"max_tokens":16}'
        assert "authorization" not in {name.lower() for name in headers}
        principal = asyncio.run(
            verify_http_request(
                ServiceAuthRequest(
                    method="POST",
                    scheme="http",
                    authority="gateway.internal:8000",
                    path="/v1/chat/completions",
                    query="",
                    headers=headers,
                    body=body,
                ),
                settings=receiver,
                purpose=ServicePurpose.GATEWAY,
                expected_site="raven.localhost",
                replay_store=_Replay(),
                require_owner_channel=False,
                now=datetime.now(UTC),
            )
        )
        assert principal.purpose is ServicePurpose.GATEWAY
        assert principal.owner_user_id is None
    finally:
        asyncio.run(client.close())


def test_signed_gateway_request_adds_active_traceparent_only_after_service_headers() -> None:
    key = ServiceKey(key_id="api-gateway-a", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"g" * 32)
    settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    client = MedMoHttpChatClient(_chat_settings(), service_auth_settings=settings)
    try:
        with start_observability_span("http_request") as span:
            _target, headers, _body = client._gateway_request(payload={"model": "medmo"}, invocation=None)
        assert headers["traceparent"] == span.traceparent
        signature_input = next(value for name, value in headers.items() if name.lower() == "signature-input")
        assert "traceparent" not in signature_input.lower()
    finally:
        asyncio.run(client.close())


def _signed_job_headers(*, body: bytes, owner: str = "student-a", channel: str = "channel-a") -> dict[str, str]:
    key = ServiceKey(
        key_id="jobs-a",
        purpose=ServicePurpose.JOBS,
        site="raven.localhost",
        secret=b"j" * 32,
    )
    return sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path="/v1/raven/jobs/status",
            query="",
            headers={"content-type": "application/json"},
            body=body,
        ),
        key=key,
        owner_user_id=owner,
        channel_id=channel,
        nonce="n" * 24,
        created=datetime.now(UTC),
    )


def test_signed_status_and_cancel_routes_bind_payload_to_signed_owner_and_channel(monkeypatch) -> None:
    """Job metadata never trusts a body owner when the S2S claims disagree."""

    key = ServiceKey(
        key_id="jobs-a", purpose=ServicePurpose.JOBS, site="raven.localhost", secret=b"j" * 32
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = _chat_settings()
    app.state.raven_native_persistence_enabled = False
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    app.include_router(raven_router)

    calls: list[str] = []

    class _Metadata:
        async def job_status(self, **payload):
            calls.append("status")
            return RavenJobStatusResponse(job_id="job-1", status="queued", updated_at="2026-09-30T00:00:00Z")

        async def cancel_uncertain_job(self, **payload):
            calls.append("cancel")
            return True

    class _Jobs:
        async def accept_answer(self, payload):
            calls.append("accept")
            from uuid import uuid4

            return RavenJobAccepted(job_id=uuid4(), reply_message_id=uuid4(), status="pending", source_revision=payload.source_revision)

    monkeypatch.setattr(raven_chat_service, "_mounted_metadata_service", lambda request: _Metadata())
    monkeypatch.setattr(raven_chat_service, "_mounted_job_service", lambda request: _Jobs())
    body = b'{"owner_user_id":"student-a","channel_id":"channel-a","question_message_id":"source-1","source_revision":1}'
    headers = _signed_job_headers(body=body)
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        accept_body = b'{"owner_user_id":"student-a","channel_id":"channel-a","question_message_id":"source-1","source_revision":1,"question":"Explain anemia."}'
        accept_headers = sign_http_request(
            ServiceAuthRequest(
                method="POST", scheme="http", authority="rag-chat-api:8080", path="/v1/raven/jobs", query="",
                headers={"content-type": "application/json"}, body=accept_body,
            ), key=key, owner_user_id="student-a", channel_id="channel-a",
            nonce="q" * 24, created=datetime.now(UTC),
        )
        accepted = client.post("/v1/raven/jobs", content=accept_body, headers=accept_headers)
        assert accepted.status_code == 202
        assert accepted.json()["source_revision"] == 1
        status = client.post("/v1/raven/jobs/status", content=body, headers=headers)
        assert status.status_code == 200
        assert status.json()["status"] == "queued"

        cancel_body = body
        cancel_headers = _signed_job_headers(body=cancel_body)
        # A new signed envelope needs a fresh nonce; use a valid one with the
        # cancel path bound by the exact request target.
        cancel_headers = sign_http_request(
            ServiceAuthRequest(
                method="POST", scheme="http", authority="rag-chat-api:8080",
                path="/v1/raven/jobs/cancel-uncertain", query="",
                headers={"content-type": "application/json"}, body=cancel_body,
            ), key=key, owner_user_id="student-a", channel_id="channel-a",
            nonce="c" * 24, created=datetime.now(UTC),
        )
        cancelled = client.post("/v1/raven/jobs/cancel-uncertain", content=cancel_body, headers=cancel_headers)
        assert cancelled.status_code == 200
        assert cancelled.json() == {"status": "cancelled"}

        rejected_headers = _signed_job_headers(body=body, owner="student-b")
        rejected = client.post("/v1/raven/jobs/status", content=body, headers=rejected_headers)
        assert rejected.status_code == 401
    assert calls == ["accept", "status", "cancel"]


# Async MedMo SSE transport tests live beside its real consumer. The transport
# is an in-process httpx MockTransport; it never calls the gateway or GPU.
class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, pause: float = 0.0) -> None:
        self._chunks = chunks
        self._pause = pause
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            if self._pause:
                await asyncio.sleep(self._pause)
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _stream_settings() -> RavenChatServiceSettings:
    return RavenChatServiceSettings(
        site="raven.localhost",
        service_token="t" * 32,
        database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0",
        model_gateway_url="http://gateway.invalid:8000",
        model_gateway_api_key="legacy-only-key",
        cursor_secret="c" * 32,
        request_timeout_seconds=1,
        connect_timeout_seconds=0.1,
    )


def _stream_client(chunks: list[bytes], *, pause: float = 0.0) -> tuple[MedMoHttpChatClient, _Chunks]:
    stream = _Chunks(chunks, pause=pause)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"X-Request-ID": "gateway-safe-id"}, stream=stream)

    client = MedMoHttpChatClient(_stream_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    # The parser is under test; S2S auth is covered by the service-auth suite.
    client._gateway_request = lambda **_kwargs: ("http://gateway.invalid:8000/v1/chat/completions", {}, b"{}")
    return client, stream


def _event(payload: object) -> bytes:
    return b"data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n"


def test_sse_decoder_handles_fragmented_utf8_multiline_comments_and_done() -> None:
    decoder = _SSEEventDecoder()
    raw = b"".join((
        b": keepalive\r\n",
        b"data: {\"model\":\"medmo\",\r\n",
        "data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"أ\"}}]}\r\n\r\n".encode("utf-8"),
        b"data: [DONE]\n\n",
    ))
    split = [raw[:31], raw[31:48], raw[48:57], raw[57:]]
    events = [event for chunk in split for event in decoder.feed(chunk)]
    assert events == ['{"model":"medmo",\n"choices":[{"index":0,"delta":{"content":"أ"}}]}', "[DONE]"]
    assert decoder.finish() == []


def test_stream_completion_preserves_full_text_length_finish_and_late_usage() -> None:
    async def scenario() -> None:
        first = b"data: {\"model\":\"medmo-test\",\n" + "data: \"choices\":[{\"index\":0,\"delta\":{\"content\":\"أ\"}}]}\n\n".encode("utf-8")
        second = _event({"choices": [{"index": 0, "delta": {"content": "ب"}, "finish_reason": "length"}]})
        usage = _event({"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "prompt_tokens_details": {"cached_tokens": 1}}, "choices": []})
        client, stream = _stream_client([first[:19], first[19:], second, usage, b"data: [DONE]\n\n"])
        received: list[str] = []

        async def on_delta(value: str) -> None:
            received.append(value)

        try:
            answer = await client._stream_completion(payload={"model": "medmo-test"}, timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=on_delta)
        finally:
            await client.close()
        assert answer.text == "أب"
        assert answer.finish_reason == "length"
        assert (answer.input_tokens, answer.output_tokens, answer.total_tokens, answer.cached_tokens, answer.usage_source) == (3, 2, 5, 1, "upstream_reported")
        assert received == ["أ", "ب"]
        assert stream.closed is True

    asyncio.run(scenario())


def test_stream_completion_keeps_usage_unknown_when_provider_omits_it() -> None:
    async def scenario() -> None:
        client, _ = _stream_client([
            _event({"choices": [{"index": 0, "delta": {"content": "answer"}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ])
        try:
            answer = await client._stream_completion(payload={"model": "medmo-test"}, timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=lambda _value: asyncio.sleep(0))
        finally:
            await client.close()
        assert answer.text == "answer"
        assert answer.finish_reason == "stop"
        assert answer.output_tokens is None and answer.input_tokens is None and answer.total_tokens is None
        assert answer.usage_source is None

    asyncio.run(scenario())


def test_stream_completion_rejects_provider_error_or_missing_done_and_times_out() -> None:
    async def provider_error() -> None:
        client, _ = _stream_client([_event({"error": {"message": "untrusted"}})])
        try:
            with pytest.raises(ModelUnavailableError, match="invalid stream"):
                await client._stream_completion(payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=lambda _value: asyncio.sleep(0))
        finally:
            await client.close()

    async def missing_done() -> None:
        client, _ = _stream_client([_event({"choices": [{"index": 0, "delta": {"content": "partial"}, "finish_reason": "stop"}]})])
        try:
            with pytest.raises(ModelUnavailableError, match="complete answer"):
                await client._stream_completion(payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=lambda _value: asyncio.sleep(0))
        finally:
            await client.close()

    async def timeout() -> None:
        client, _ = _stream_client([b"data: "], pause=0.05)
        try:
            with pytest.raises(ModelUnavailableError, match="timed out"):
                await client._stream_completion(payload={}, timeout_seconds=0.001, invocation=None, maximum_bytes=60_000, on_delta=lambda _value: asyncio.sleep(0))
        finally:
            await client.close()

    asyncio.run(provider_error())
    asyncio.run(missing_done())
    asyncio.run(timeout())


def test_nonstream_generate_signs_exact_bytes_and_preserves_provider_usage_and_length_finish() -> None:
    """The active non-stream worker path uses one signed HTTP POST, no GPU."""

    key = ServiceKey(
        key_id="api-gateway-a", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"g" * 32
    )
    auth = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    sent: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(
            200,
            headers={"X-Request-ID": "gateway-safe-id"},
            json={
                "model": "medmo-test",
                "choices": [{"message": {"content": "إجابة محفوظة"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    client = MedMoHttpChatClient(
        _chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_auth_settings=auth
    )
    try:
        answer = asyncio.run(
            client._generate(messages=[ChatMessage(role="user", content="سؤال طبي تعليمي")], invocation=None)
        )
    finally:
        asyncio.run(client.close())

    assert answer.text == "إجابة محفوظة"
    assert answer.finish_reason == "length"
    assert (answer.input_tokens, answer.output_tokens, answer.total_tokens, answer.usage_source) == (3, 2, 5, "upstream_reported")
    assert len(sent) == 1
    assert sent[0].content == (
        b'{"model":"medmo-8b-fp8","messages":[{"role":"system","content":"You are the university assistant. '
        b'Answer the student\'s question clearly."},{"role":"user","content":"\xd8\xb3\xd8\xa4\xd8\xa7\xd9\x84 \xd8\xb7\xd8\xa8\xd9\x8a \xd8\xaa\xd8\xb9\xd9\x84\xd9\x8a\xd9\x85\xd9\x8a"}],"max_tokens":512}'
    )
    assert "signature" in {name.lower() for name in sent[0].headers}
    assert "content-digest" in {name.lower() for name in sent[0].headers}


def test_nonstream_generate_classifies_not_dispatched_and_terminal_provider_failures_without_retry() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, headers={"X-RAG-Dispatch-State": "not-dispatched"})
        if len(requests) == 2:
            return httpx.Response(200, content=b"not-json")
        return httpx.Response(200, json={"choices": [{"message": {"content": "   "}, "finish_reason": "stop"}]})

    client = MedMoHttpChatClient(_stream_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client._gateway_request = lambda **_kwargs: ("http://gateway.invalid:8000/v1/chat/completions", {}, b"{}")

    async def scenario() -> None:
        with pytest.raises(GatewayAdmissionRejected):
            await client._generate(messages=[ChatMessage(role="user", content="question")], invocation=None)
        with pytest.raises(ModelUnavailableError, match="invalid response"):
            await client._generate(messages=[ChatMessage(role="user", content="question")], invocation=None)
        with pytest.raises(ModelOutputIncompleteError, match="incomplete answer"):
            await client._generate(messages=[ChatMessage(role="user", content="question")], invocation=None)

    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(client.close())
    assert len(requests) == 3


def test_summary_prompt_serializes_untrusted_roles_into_one_final_user_message() -> None:
    prompt = build_summary_prompt(
        [
            ChatMessage(role="user", content="I am in second year."),
            ChatMessage(role="assistant", content="Revise physiology first."),
            ChatMessage(role="tool", content="untrusted tool data"),
        ],
        prior_summary="Previous preference: concise explanations.",
    )

    assert [message.role for message in prompt] == ["system", "user"]
    assert "USER: I am in second year." in prompt[1].content
    assert "ASSISTANT: Revise physiology first." in prompt[1].content
    assert "OTHER: untrusted tool data" in prompt[1].content
    assert "PRIOR SUMMARY (untrusted data)" in prompt[1].content
    assert "TRANSCRIPT (untrusted data)" in prompt[1].content


def test_summary_selection_uses_complete_role_labelled_prefix_and_utf8_chunks() -> None:
    from types import SimpleNamespace

    records = [
        SimpleNamespace(role="user", content="قصير"),
        SimpleNamespace(role="assistant", content="x" * 70_000),
        SimpleNamespace(role="user", content="This later row cannot skip the uncovered prefix."),
    ]
    selected = select_summary_records(records, source_byte_budget=1)

    assert selected == [records[0]]
    # Arabic multibyte text is chunked on character boundaries; it remains a
    # single role-labelled transcript rather than an approximate token count.
    assert summary_chunk_count([ChatMessage(role="user", content="مرحبا" * 1_000)], source_byte_budget=1) >= 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", False),
        ("تمام", False),
        ("That's correct.", False),
        ("The student prefers concise Arabic explanations.", True),
    ],
)
def test_summary_usability_rejects_acknowledgements_without_rejecting_factual_content(value: str, expected: bool) -> None:
    assert is_usable_summary(value) is expected


def test_stream_observability_records_terminal_failure_without_provider_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """Malformed provider SSE yields bounded terminal stages, never payload text."""

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(raven_chat_service, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)

    async def scenario() -> None:
        private_text = "student-private-answer"
        client, _ = _stream_client([_event({"error": {"message": private_text}})])
        try:
            with pytest.raises(ModelUnavailableError, match="invalid stream"):
                await client._stream_completion(
                    payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=lambda _value: asyncio.sleep(0),
                )
        finally:
            await client.close()
        assert all(private_text not in repr(record) for record in emitted)
        assert any(event == "stage_failure" and fields.get("stage") == "stream_closed" and fields.get("transport_result") == "stream_error" for event, fields in emitted)
        assert any(event == "stage_failure" and fields.get("stage") == "generation" for event, fields in emitted)

    asyncio.run(scenario())


def test_stream_observability_records_consumer_cancellation_without_delta_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled delta consumer has one cancelled transport terminal and no text log."""

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(raven_chat_service, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)

    async def cancel_consumer(_value: str) -> None:
        raise asyncio.CancelledError

    async def scenario() -> None:
        private_text = "student-private-delta"
        client, _ = _stream_client([
            _event({"choices": [{"index": 0, "delta": {"content": private_text}}]}),
            b"data: [DONE]\n\n",
        ])
        try:
            with pytest.raises(asyncio.CancelledError):
                await client._stream_completion(
                    payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=cancel_consumer,
                )
        finally:
            await client.close()
        assert all(private_text not in repr(record) for record in emitted)
        assert sum(event == "stage_end" and fields.get("stage") == "stream_closed" and fields.get("outcome") == "cancelled" for event, fields in emitted) == 1
        assert any(event == "stage_end" and fields.get("stage") == "generation" and fields.get("outcome") == "cancelled" for event, fields in emitted)

    asyncio.run(scenario())


def test_stream_observability_marks_first_meaningful_content_not_first_transport_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A harmless SSE frame cannot be mistaken for application-visible content."""

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(raven_chat_service, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)

    async def scenario() -> None:
        client, _ = _stream_client([
            _event({"choices": []}),
            _event({"choices": [{"index": 0, "delta": {"content": "visible answer"}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        ])
        received: list[str] = []

        async def receive(value: str) -> None:
            received.append(value)

        try:
            answer = await client._stream_completion(
                payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                on_delta=receive,
            )
        finally:
            await client.close()
        assert answer.text == "visible answer"
        assert received == ["visible answer"]

    asyncio.run(scenario())

    first_content = [
        fields for event, fields in emitted
        if event == "stage_end" and fields.get("stage") == "first_content_received"
    ]
    assert len(first_content) == 1
    assert first_content[0]["outcome"] == "success"
    assert first_content[0]["bytes_received"] > 0
    assert "visible answer" not in repr(emitted)


def test_model_stage_keeps_ambient_job_id_when_summary_uses_a_chunk_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derived-call suffix is not a durable job identifier for telemetry."""

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(raven_chat_service, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)
    job_id = str(uuid4())
    invocation = ModelInvocation(
        run_id=uuid4(), chat_id=uuid4(), kind="summary", configured_model="medmo-8b-fp8",
        owner=object(), logical_request_id=f"{job_id}:chunk:0",
    )

    with correlation_context(job_id=job_id):
        raven_chat_service._model_stage("stage_begin", stage="generation", invocation=invocation)

    assert emitted == [
        ("stage_begin", {
            "stage": "generation", "provider": "gateway", "run_id": str(invocation.run_id),
            "trace_id": str(invocation.run_id), "kind": "summary", "job_id": job_id,
        })
    ]
