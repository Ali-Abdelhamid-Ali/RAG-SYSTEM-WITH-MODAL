from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import scr.integrations.raven_chat_service as raven_chat_service
from scr.model_cost_ledger import LEDGER_PATH_ENV
from test.scr.test_model_cost_ledger import approved_test_envelope
from scr.observability import correlation_context, start_observability_span
from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.integrations.raven_chat_service import (
    GatewayAdmissionRejected,
    MedMoHttpChatClient,
    ModelOutputIncompleteError,
    ModelUnavailableError,
    _SSEEventDecoder,
    RavenChatServiceSettings,
    RavenJobAccepted,
    RavenJobStatusResponse,
    RavenTerminalAnswerMetadata,
    RavenReplyCitationsRequest,
    raven_router,
    build_summary_prompt,
    is_usable_summary,
    select_summary_records,
    _render_summary_transcript,
    _summary_chunk_budget,
    _utf8_chunks,
)
from scr.prompt_budget import (
    MAX_ANSWER_TOKENS,
    MIN_ANSWER_TOKENS,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    input_token_capacity,
)
from scr.stores.access.backend_client import ChatMessage, StudentAccessContext
from scr.stores.library.answer_contract import structured_answer_json_schema
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.shared.service_auth import (
    MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES,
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


def _arm_synthetic_v2_allocation(tmp_path, monkeypatch, *, auxiliary_key_ids: list[str]) -> None:
    historical = tmp_path / "historical.json"
    historical.write_text(json.dumps({"version": 1, "limit": 60, "attempts": []}))
    historical.chmod(0o600)
    now = datetime.now(UTC)
    policy = "a" * 64
    allocation = tmp_path / "allocation.json"
    allocation.write_text(json.dumps({
        "version": 2, "allocation_id": "synthetic", "approval": "explicitly-approved", "policy_digest": policy,
        "historical_ledger_sha256": sha256(historical.read_bytes()).hexdigest(), "historical_ledger_path": str(historical),
        "starts_at": (now - timedelta(minutes=1)).isoformat(), "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "limits": {"answer": 1, "auxiliary": 1, "embedding": 0, "rerank": 0},
        "estimated_micro_usd_per_call": {"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
        "max_estimated_micro_usd": 2, "auxiliary_key_ids": auxiliary_key_ids,
    }))
    allocation.chmod(0o600)
    monkeypatch.setenv("RAVEN_EVALUATION_BUDGET_V2_ENABLED", "true")
    monkeypatch.setenv("RAVEN_EVALUATION_ALLOCATION_PATH", str(allocation))
    monkeypatch.setenv("RAVEN_EVALUATION_POLICY_DIGEST", policy)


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


def test_an_oversized_answer_cap_names_both_variables_and_the_maximum_but_not_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First-question finding 6: the operator's file sets the isolated name.

    ``.api.runtime.env`` holds ``RAVEN_ISOLATED_MAX_NEW_TOKENS``, which
    ``api.compose.yml`` maps onto ``RAVEN_CHAT_MAX_NEW_TOKENS``.  The startup
    refusal must point at both names and state the allowed maximum, and must
    never echo the configured value, which comes from a private file.
    """

    distinctive = "7919"
    for name, value in {
        "RAVEN_CHAT_SITE": "raven.localhost",
        "RAVEN_CHAT_SERVICE_TOKEN": "t" * 32,
        "DATABASE_URL": "mysql+pymysql://unused",
        "RAVEN_CHAT_REDIS_URL": "redis://unused:6379/0",
        "MODEL_GATEWAY_URL": "http://gateway.internal:8000",
        "MODEL_GATEWAY_API_KEY": "legacy-only-key",
        "RAVEN_CHAT_MAX_NEW_TOKENS": distinctive,
    }.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(raven_chat_service.ServiceConfigurationError) as refused:
        RavenChatServiceSettings.from_environment()
    message = str(refused.value)
    assert "RAVEN_CHAT_MAX_NEW_TOKENS" in message
    assert "RAVEN_ISOLATED_MAX_NEW_TOKENS" in message
    assert f"maximum is {MAX_ANSWER_TOKENS}" in message
    assert distinctive not in message
    monkeypatch.setenv("RAVEN_CHAT_MAX_NEW_TOKENS", "not-a-number-7919")
    with pytest.raises(raven_chat_service.ServiceConfigurationError) as malformed:
        RavenChatServiceSettings.from_environment()
    assert "7919" not in str(malformed.value)


def test_raven_chat_settings_default_to_the_approved_512_token_cap() -> None:
    """A new deployment gets the same answer budget as the isolated runtime.

    2026-10-04 decision: the answer cap is 512 (supersedes the earlier 2000).
    """

    assert _chat_settings().max_new_tokens == 512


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


def test_signed_gateway_uses_dedicated_auxiliary_principal_only_for_title_and_summary(tmp_path, monkeypatch) -> None:
    """Invocation kind, never request data, selects the Gateway principal."""
    primary = ServiceKey(
        key_id="gateway-answer", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"a" * 32,
    )
    auxiliary = ServiceKey(
        key_id="gateway-auxiliary", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"b" * 32,
    )
    sender = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(primary, auxiliary),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    receiver = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="gateway.internal:8000", keys=(primary, auxiliary),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    _arm_synthetic_v2_allocation(tmp_path, monkeypatch, auxiliary_key_ids=["gateway-auxiliary"])
    settings = replace(_chat_settings(), gateway_key_id="gateway-answer", auxiliary_gateway_key_id="gateway-auxiliary")
    client = MedMoHttpChatClient(settings, service_auth_settings=sender)
    owner = StudentAccessContext(user_id="student-a", role="student", course_offering_ids=())
    try:
        for kind, expected_key_id in (("answer", "gateway-answer"), ("query_rewrite", "gateway-answer"), ("title", "gateway-auxiliary"), ("summary", "gateway-auxiliary")):
            invocation = ModelInvocation(run_id=uuid4(), chat_id=uuid4(), kind=kind, configured_model="medmo-test", owner=owner)
            target, headers, body = client._gateway_request(
                payload={"model": "medmo-test", "messages": [{"role": "user", "content": "caller cannot select a category"}], "max_tokens": 1},
                invocation=invocation,
            )
            principal = asyncio.run(
                verify_http_request(
                    ServiceAuthRequest(method="POST", scheme="http", authority="gateway.internal:8000", path="/v1/chat/completions", query="", headers=headers, body=body),
                    settings=receiver, purpose=ServicePurpose.GATEWAY, expected_site="raven.localhost",
                    replay_store=_Replay(), require_owner_channel=False, now=datetime.now(UTC),
                )
            )
            assert target == "http://gateway.internal:8000/v1/chat/completions"
            assert principal.key_id == expected_key_id
    finally:
        asyncio.run(client.close())


def test_armed_auxiliary_budget_refuses_missing_primary_or_unbound_auxiliary_principal(tmp_path, monkeypatch) -> None:
    primary = ServiceKey(
        key_id="gateway-answer", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"a" * 32,
    )
    auth = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(primary,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    _arm_synthetic_v2_allocation(tmp_path, monkeypatch, auxiliary_key_ids=["gateway-other"])
    with pytest.raises(raven_chat_service.ServiceConfigurationError, match="GATEWAY_KEY_ID"):
        _chat_settings().validate()
    with pytest.raises(raven_chat_service.ServiceConfigurationError, match="distinct active"):
        MedMoHttpChatClient(
            replace(_chat_settings(), gateway_key_id="gateway-answer", auxiliary_gateway_key_id="gateway-answer"),
            service_auth_settings=auth,
        )
    with pytest.raises(raven_chat_service.ServiceConfigurationError, match="does not bind"):
        MedMoHttpChatClient(
            replace(_chat_settings(), gateway_key_id="gateway-answer", auxiliary_gateway_key_id="gateway-auxiliary"),
            service_auth_settings=ServiceAuthSettings(
                mode="signed", environment="isolated", authority="api.internal:8080",
                keys=(primary, ServiceKey(key_id="gateway-auxiliary", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"b" * 32)),
                replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
            ),
        )


def test_signed_gateway_request_allows_a_verified_inline_image_over_the_generic_cap() -> None:
    """The native image envelope is allowed only on signed chat completions."""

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
    image_bytes = b"x" * 77_763
    image = VerifiedNativeImageAttachment(
        reference=NativeImageAttachmentReference(
            attachment_id="image-message",
            source_message_id="question-message",
            source_revision=2,
            server_handle="private-file",
            media_type="image/jpeg",
            byte_size=len(image_bytes),
            sha256=sha256(image_bytes).hexdigest(),
        ),
        content=image_bytes,
    )
    payload = {
        "model": "medmo-test",
        "max_tokens": 2000,
        "messages": [
            {"role": "system", "content": "system"},
            raven_chat_service._gateway_chat_message(
                ChatMessage(role="user", content="Describe the image.", image=image)
            ),
        ],
    }
    client = MedMoHttpChatClient(_chat_settings(), service_auth_settings=sender)
    try:
        target, headers, body = client._gateway_request(payload=payload, invocation=None)
        assert target.endswith("/v1/chat/completions")
        assert MAX_SIGNED_BODY_BYTES < len(body) < MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES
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
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    app.include_router(raven_router)

    calls: list[str] = []

    from scr.integrations.raven_native_source import VerifiedRavenSource

    class _Lifecycle:
        """The native resolver is now the only acceptance and subject check."""

        def resolve_question(self, *, access, channel_id, message_id):
            calls.append("resolve")
            now = datetime(2026, 10, 1, 12, tzinfo=UTC)
            return VerifiedRavenSource(
                owner_user_id=access.user_id, assigned_bot_id="bot-a", site="raven.localhost",
                conversation_channel_id=channel_id, message_channel_id=channel_id, source_title=None,
                channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
                message_id=message_id, content="Explain anemia.", message_created_at=now,
                role="user", source_key="a" * 64, source_revision=1,
            )

        async def accept_verified_source(self, source, *, library_selection):
            calls.append("accept")
            from uuid import uuid4

            return RavenJobAccepted(
                job_id=uuid4(), reply_message_id=uuid4(), status="pending", source_revision=source.source_revision
            )

    app.state.raven_native_job_lifecycle = _Lifecycle()

    class _Metadata:
        async def job_status(self, **payload):
            calls.append("status")
            return RavenJobStatusResponse(
                job_id="job-1",
                status="delivered",
                updated_at="2026-09-30T00:00:00Z",
                terminal=RavenTerminalAnswerMetadata(
                    outcome="model", finish_reason="length", fallback_status="none"
                ),
            )

        async def cancel_uncertain_job(self, **payload):
            calls.append("cancel")
            return True

        async def terminal_answer_for_reply(self, **payload):
            calls.append("terminal")
            return {
                "state": "available",
                "terminal": {
                    "outcome": "model", "finish_reason": "length", "fallback_status": "none",
                    "observation_kind": "visual_observation",
                },
            }

    monkeypatch.setattr(raven_chat_service, "_mounted_metadata_service", lambda request: _Metadata())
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
        assert status.json()["status"] == "delivered"
        assert status.json()["terminal"] == {
            "outcome": "model", "finish_reason": "length", "fallback_status": "none",
        }

        reply_body = b'{"owner_user_id":"student-a","channel_id":"channel-a","reply_message_id":"reply-1"}'
        reply_headers = sign_http_request(
            ServiceAuthRequest(
                method="POST", scheme="http", authority="rag-chat-api:8080",
                path="/v1/raven/jobs/terminal/reply", query="",
                headers={"content-type": "application/json"}, body=reply_body,
            ), key=key, owner_user_id="student-a", channel_id="channel-a",
            nonce="r" * 24, created=datetime.now(UTC),
        )
        terminal = client.post("/v1/raven/jobs/terminal/reply", content=reply_body, headers=reply_headers)
        assert terminal.status_code == 200
        assert terminal.json() == {
            "state": "available",
            "terminal": {
                "outcome": "model", "finish_reason": "length", "fallback_status": "none",
                "observation_kind": "visual_observation",
            },
        }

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
    # The signed owner is re-resolved against Raven before every source-bound
    # route; the reply-bound terminal route reads by reply identity instead.
    assert calls == ["resolve", "accept", "resolve", "status", "terminal", "resolve", "cancel"]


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


def test_streaming_transport_accepts_the_reviewed_structured_response_format() -> None:
    """Mock SSE proves the provider path carries schema output without a model call."""
    events = [
        _event({"choices": [{"index": 0, "delta": {"content": "{\\\"text\\\":\\\"ok\\\"}"}, "finish_reason": "stop"}]}),
        _event({"choices": []}), b"data: [DONE]\n\n",
    ]
    client, _stream = _stream_client(events)
    captured: dict[str, object] = {}
    client._gateway_request = lambda *, payload, invocation: (
        captured.setdefault("payload", payload) and "http://gateway.invalid:8000/v1/chat/completions", {}, b"{}"
    )
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "raven_library_answer_v1", "strict": True, "schema": structured_answer_json_schema()},
    }
    visible: list[str] = []

    async def on_delta(text: str) -> None:
        visible.append(text)

    async def scenario() -> None:
        try:
            await client._generate(
                messages=[ChatMessage(role="user", content="question")], invocation=None,
                response_format=response_format, on_delta=on_delta,
            )
        finally:
            await client.close()

    asyncio.run(scenario())
    assert captured["payload"]["response_format"] == response_format
    assert visible == ['{\\"text\\":\\"ok\\"}']


def test_transport_accepts_only_the_reviewed_visual_only_structured_format() -> None:
    """The v2 schema is an explicit service-shaped variant, not caller data."""
    from scr.integrations.raven_chat_service import _validated_structured_answer_response_format

    visual = {
        "type": "json_schema",
        "json_schema": {
            "name": "raven_library_answer_v2",
            "strict": True,
            "schema": structured_answer_json_schema(allow_visual_observation=True),
        },
    }
    assert _validated_structured_answer_response_format(visual) == visual
    with pytest.raises(ValueError, match="structured answer response format"):
        _validated_structured_answer_response_format({
            **visual,
            "json_schema": {**visual["json_schema"], "name": "caller-defined"},
        })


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


def test_stream_completion_treats_the_query_gateway_timeout_event_as_uncertain() -> None:
    async def scenario() -> None:
        client, _ = _stream_client([_event({"error": {"code": "stream_timeout"}})])
        try:
            with pytest.raises(ModelUnavailableError, match="timed out"):
                await client._stream_completion(
                    payload={}, timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=lambda _value: asyncio.sleep(0),
                )
        finally:
            await client.close()

    asyncio.run(scenario())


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


def test_nonstream_generate_forwards_only_the_reviewed_structured_response_format() -> None:
    """Mock transport proves payload shaping without a Gateway or model call."""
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
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})

    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "raven_library_answer_v1", "strict": True,
            "schema": structured_answer_json_schema(),
        },
    }
    client = MedMoHttpChatClient(
        _chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_auth_settings=auth
    )
    try:
        asyncio.run(client._generate(
            messages=[ChatMessage(role="user", content="question")], invocation=None, response_format=response_format,
        ))
    finally:
        asyncio.run(client.close())

    assert json.loads(sent[0].content)["response_format"] == response_format


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("structured", [False, True])
def test_native_worker_graph_and_http_transport_preserve_structured_profile(streaming, structured) -> None:
    from scr.integrations.raven_job_service import _generate_with_telemetry, _structured_answer_response_format
    from scr.gpu_modal.query_path_inference.http_server import _validate_chat_payload

    key = ServiceKey(key_id="api-gateway-a", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"g" * 32)
    auth = ServiceAuthSettings(mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True)
    sent = []
    visible = []
    answer_text = '{"kind":"answer","text":"ok","citations":[]}' if structured else "ok"

    async def handler(request):
        sent.append(request)
        payload = json.loads(request.content)
        assert await _validate_chat_payload(dict(payload), max_new_tokens=512) is streaming
        if streaming:
            return httpx.Response(200, stream=_Chunks([
                _event({"choices": [{"index": 0, "delta": {"content": answer_text}, "finish_reason": "stop"}]}),
                b"data: [DONE]\n\n",
            ]))
        return httpx.Response(200, json={"choices": [{"message": {"content": answer_text}, "finish_reason": "stop"}]})

    async def on_delta(value):
        visible.append(value)

    async def scenario():
        client = MedMoHttpChatClient(_chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_auth_settings=auth)
        arguments = dict(user_id="student-a", chat_id=None, messages=[ChatMessage(role="user", content="question")], invocation=None)
        if structured:
            arguments["response_format"] = _structured_answer_response_format()
        if streaming:
            arguments["on_delta"] = on_delta
        try:
            answer = await _generate_with_telemetry(client, **arguments)
            assert answer.text == answer_text
        finally:
            await client.close()

    asyncio.run(scenario())
    assert len(sent) == 1
    payload = json.loads(sent[0].content)
    assert payload["max_tokens"] == 512
    assert payload.get("response_format") == (_structured_answer_response_format() if structured else None)
    assert visible == ([answer_text] if streaming else [])


@pytest.mark.parametrize("streaming", [False, True])
def test_native_worker_rejects_unreviewed_schema_before_transport(streaming) -> None:
    from scr.integrations.raven_job_service import _generate_with_telemetry

    calls = []
    async def handler(request):
        calls.append(request)
        raise AssertionError("invalid schema must not reach transport")

    async def scenario():
        client = MedMoHttpChatClient(_chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        try:
            with pytest.raises(ValueError, match="structured answer response format"):
                await _generate_with_telemetry(client, user_id="student-a", chat_id=None,
                    messages=[ChatMessage(role="user", content="question")], invocation=None,
                    response_format={"type": "arbitrary"}, on_delta=(lambda _text: asyncio.sleep(0)) if streaming else None)
        finally:
            await client.close()
    asyncio.run(scenario())
    assert calls == []


def test_native_worker_does_not_drop_structured_schema_for_legacy_client() -> None:
    from scr.integrations.raven_job_service import _generate_with_telemetry, _structured_answer_response_format

    class LegacyClient:
        calls = 0

        async def generate(self, *, user_id, chat_id, messages):
            self.calls += 1
            return "legacy answer"

    async def scenario():
        client = LegacyClient()
        arguments = dict(user_id="student-a", chat_id=None, messages=[ChatMessage(role="user", content="question")], invocation=None)
        with pytest.raises(ModelUnavailableError, match="structured output"):
            await _generate_with_telemetry(client, **arguments, response_format=_structured_answer_response_format())
        assert client.calls == 0
        assert await _generate_with_telemetry(client, **arguments) == "legacy answer"
        assert client.calls == 1

    asyncio.run(scenario())


def test_server_generated_model_run_id_is_the_only_cancellation_correlation_field() -> None:
    """The backend sends an opaque request_id, never an SGLang rid."""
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
        return httpx.Response(200, json={"model": "medmo-test", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    invocation = ModelInvocation(
        run_id=uuid4(), chat_id=uuid4(), kind="answer", configured_model="medmo-test",
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
    )
    client = MedMoHttpChatClient(
        _chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_auth_settings=auth
    )
    try:
        asyncio.run(client._generate(messages=[ChatMessage(role="user", content="question")], invocation=invocation))
    finally:
        asyncio.run(client.close())

    payload = json.loads(sent[0].content)
    assert payload["request_id"] == str(invocation.run_id)
    assert "rid" not in payload


def test_native_verified_image_reaches_gateway_but_never_model_run_prompt_snapshot() -> None:
    image = VerifiedNativeImageAttachment(
        reference=NativeImageAttachmentReference(
            attachment_id="image-message", source_message_id="question-message", source_revision=2,
            server_handle="private-file", media_type="image/png", byte_size=4,
            sha256="9f64a747e1b97f131fabb6b447296c9b6f0201e79fb3c5356e6c77e89b6a806a",
        ),
        content=b"\x01\x02\x03\x04",
    )
    payload = {
        "model": "medmo-test",
        "max_tokens": 2000,
        "messages": [
            {"role": "system", "content": "system"},
            raven_chat_service._gateway_chat_message(
                ChatMessage(role="user", content="صف الرسم", image=image)
            ),
        ],
    }
    content = payload["messages"][1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "صف الرسم"}
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AQIDBA=="
    invocation = ModelInvocation(
        run_id=uuid4(), chat_id=uuid4(), kind="answer", configured_model="medmo-test",
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
    )
    snapshot = raven_chat_service._with_actual_request_snapshot(invocation, payload)
    assert snapshot is not None
    assert [item.content for item in snapshot.prompt_messages] == ["system", "صف الرسم"]
    assert "data:image" not in repr(snapshot.prompt_messages)


def test_gateway_signing_failure_is_terminally_audited_before_any_http_post() -> None:
    """Only the typed signer failure proves that no model request was sent."""

    sent: list[httpx.Request] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "unused"}}]})

    class Recorder:
        def __init__(self) -> None:
            self.started: list[ModelInvocation] = []
            self.finished = []

        async def start(self, invocation: ModelInvocation) -> bool:
            self.started.append(invocation)
            return True

        async def finish(self, _invocation: ModelInvocation, result) -> bool:
            self.finished.append(result)
            return True

    recorder = Recorder()
    invalid_signing_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    client = MedMoHttpChatClient(
        _chat_settings(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(transport)),
        model_run_recorder=recorder,
        service_auth_settings=invalid_signing_settings,
    )
    invocation = ModelInvocation(
        run_id=uuid4(),
        chat_id=uuid4(),
        kind="answer",
        configured_model="medmo-test",
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
    )

    async def scenario() -> None:
        with pytest.raises(raven_chat_service.GatewaySigningUnavailable):
            await client._completion(
                payload={"model": "medmo-test", "messages": [{"role": "user", "content": "question"}], "max_tokens": 16},
                timeout_seconds=5,
                invocation=invocation,
                maximum_bytes=1_000,
            )

    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(client.close())

    assert sent == []
    assert recorder.started
    assert len(recorder.finished) == 1
    finished = recorder.finished[0]
    assert (finished.outcome, finished.failure_kind, finished.upstream_http_status) == (
        "failed", "gateway_signing_unavailable", None,
    )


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
    # ``summary_chunk_count`` (no caller) was removed on 2026-10-11; this drives
    # the same helpers ``summarize_records_with_telemetry`` chunks with.
    rendered = _render_summary_transcript([ChatMessage(role="user", content="مرحبا" * 1_000)])
    budget = _summary_chunk_budget(1)
    chunks = _utf8_chunks(rendered, byte_budget=budget)
    assert len(chunks) >= 1
    assert "".join(chunks) == rendered
    assert all(len(chunk.encode("utf-8")) <= budget for chunk in chunks)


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


def test_native_job_freezes_only_the_server_resolved_library_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signed bridge payload supplies IDs; native acceptance receives the validated snapshot."""

    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_chat_service import mounted_raven_job
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.shared.service_auth import ServicePrincipal

    now = datetime(2026, 10, 1, 12, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="source-a", content="Explain anatomy.", message_created_at=now,
        role="user", source_key="a" * 64, source_revision=1,
    )
    frozen = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64,
        chapter_refs=["chapter:week-1"],
        private_resource_ids=[uuid4()],
    )
    captured: list[object] = []

    class _Lifecycle:
        def resolve_question(self, **_kwargs):
            return source

        async def accept_verified_source(self, accepted_source, *, library_selection=None):
            assert accepted_source == source
            captured.append(library_selection)
            return RavenJobAccepted(job_id=uuid4(), reply_message_id=uuid4(), status="pending", source_revision=1)

    app = FastAPI()
    app.state.raven_native_job_lifecycle = _Lifecycle()
    app.state.raven_chat_settings = _chat_settings()
    request = type("Request", (), {"app": app})()
    async def resolve_selection(*_args, **_kwargs):
        return frozen

    monkeypatch.setattr(raven_chat_service, "resolve_native_library_selection", resolve_selection)

    payload = raven_chat_service.RavenJobRequest(
        owner_user_id="student-a", channel_id="channel-a", question_message_id="source-a",
        source_revision=1, question="Explain anatomy.",
        library_selection={
            "course_ref": frozen.course_ref,
            "chapter_refs": list(frozen.chapter_refs),
            "private_resource_ids": list(frozen.private_resource_ids),
        },
    )
    principal = ServicePrincipal("jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-a", "channel-a")
    accepted = asyncio.run(mounted_raven_job(payload=payload, request=request, principal=principal))

    assert accepted.status == "pending"
    assert captured == [frozen]


def test_native_job_resolves_one_image_reference_before_freezing_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_chat_service import mounted_raven_job
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.shared.service_auth import ServicePrincipal

    now = datetime(2026, 10, 1, 12, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="source-a", content="Describe the diagram.", message_created_at=now,
        role="user", source_key="b" * 64, source_revision=2,
    )
    reference = NativeImageAttachmentReference(
        attachment_id="image-a", source_message_id="source-a", source_revision=2,
        server_handle="private-file-a", media_type="image/png", byte_size=4,
        sha256="9f64a747e1b97f131fabb6b447296c9b6f0201e79fb3c5356e6c77e89b6a806a",
    )
    captured: list[NativeLibrarySelection] = []

    class _Lifecycle:
        def resolve_question(self, **_kwargs):
            return source

        def resolve_image_reference(self, **kwargs):
            assert kwargs["question_message_id"] == source.message_id
            assert kwargs["question_source_revision"] == 2
            assert kwargs["attachment_id"] == "image-a"
            return reference

        async def accept_verified_source(self, _source, *, library_selection=None):
            captured.append(library_selection)
            return RavenJobAccepted(job_id=uuid4(), reply_message_id=uuid4(), status="pending", source_revision=2)

    app = FastAPI()
    app.state.raven_native_job_lifecycle = _Lifecycle()
    app.state.raven_chat_settings = _chat_settings()
    request = type("Request", (), {"app": app})()

    async def resolve_selection(*_args, **kwargs):
        assert kwargs["images"] == (reference,)
        return NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, images=kwargs["images"])

    monkeypatch.setattr(raven_chat_service, "resolve_native_library_selection", resolve_selection)
    payload = raven_chat_service.RavenJobRequest(
        owner_user_id="student-a", channel_id="channel-a", question_message_id="source-a", source_revision=2,
        question="Describe the diagram.", image_attachment_id="image-a",
        library_selection={"course_ref": "course/" + "a" * 64},
    )
    principal = ServicePrincipal("jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-a", "channel-a")

    asyncio.run(mounted_raven_job(payload=payload, request=request, principal=principal))
    assert captured[0].images == (reference,)


@pytest.mark.parametrize("with_selection", [False, True])
def test_job_acceptance_without_the_native_lifecycle_fails_closed(with_selection: bool) -> None:
    """There is no projection path to fall back to.

    Before the legacy mode was retired, a runtime without native persistence
    accepted a selection-free job into the ``chats``/``messages`` projection
    (which then failed at the migrated head) and refused a selection with
    ``native_library_selection_not_configured``.  Now both are the one
    refusal a runtime without the native lifecycle gives.
    """

    from fastapi import HTTPException
    from scr.integrations.raven_chat_service import mounted_raven_job
    from scr.shared.service_auth import ServicePrincipal

    app = FastAPI()
    app.state.raven_chat_settings = _chat_settings()
    request = type("Request", (), {"app": app})()
    payload = raven_chat_service.RavenJobRequest(
        owner_user_id="student-a", channel_id="channel-a", question_message_id="source-a",
        question="Explain anatomy.",
        library_selection={"course_ref": "course/" + "a" * 64} if with_selection else None,
    )
    principal = ServicePrincipal("jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-a", "channel-a")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(mounted_raven_job(payload=payload, request=request, principal=principal))

    assert (raised.value.status_code, raised.value.detail) == (503, "native_persistence_not_configured")


def test_reply_citation_request_rejects_extra_or_invalid_routing_values() -> None:
    assert RavenReplyCitationsRequest(
        owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a"
    ).reply_message_id == "reply-a"
    with pytest.raises(Exception):
        RavenReplyCitationsRequest(owner_user_id="student-a", channel_id="thread-a", reply_message_id="")
    with pytest.raises(Exception):
        RavenReplyCitationsRequest(
            owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a", unexpected="no"
        )


def test_reply_citations_route_binds_the_signed_principal_to_one_durable_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from scr.integrations.raven_chat_service import mounted_raven_reply_citations
    from scr.shared.service_auth import ServicePrincipal

    app = FastAPI()
    app.state.raven_chat_settings = _chat_settings()
    request = type("Request", (), {"app": app})()
    seen = {}

    class _Metadata:
        async def library_citations_for_reply(self, **kwargs):
            seen.update(kwargs)
            return {"state": "available", "citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 1, "rank": 1, "scope": "public"}]}

    monkeypatch.setattr(raven_chat_service, "_mounted_metadata_service", lambda _request: _Metadata())
    payload = RavenReplyCitationsRequest(owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a")
    principal = ServicePrincipal("jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-a", "thread-a")

    response = asyncio.run(mounted_raven_reply_citations(payload=payload, request=request, principal=principal))

    assert response.citations[0].model_dump() == {"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 1, "rank": 1, "scope": "public"}
    assert seen == {"owner_user_id": "student-a", "channel_id": "thread-a", "reply_message_id": "reply-a"}


def test_reply_citations_route_denies_a_cross_owner_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    from scr.integrations.raven_chat_service import mounted_raven_reply_citations
    from scr.shared.service_auth import ServicePrincipal
    from fastapi import HTTPException

    app = FastAPI()
    app.state.raven_chat_settings = _chat_settings()
    request = type("Request", (), {"app": app})()
    monkeypatch.setattr(raven_chat_service, "_mounted_metadata_service", lambda _request: pytest.fail("cross-owner reply must not be read"))
    payload = RavenReplyCitationsRequest(owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a")
    principal = ServicePrincipal("jobs-a", ServicePurpose.JOBS, "raven.localhost", "student-b", "thread-a")

    with pytest.raises(HTTPException) as raised:
        asyncio.run(mounted_raven_reply_citations(payload=payload, request=request, principal=principal))
    assert (raised.value.status_code, raised.value.detail) == (401, "unauthorized")


def test_terminal_response_visual_observation_is_additive_and_constrained() -> None:
    visual = RavenTerminalAnswerMetadata(
        outcome="model", finish_reason="stop", fallback_status="none",
        observation_kind="visual_observation",
    )
    assert visual.model_dump(mode="json", exclude_none=True)["observation_kind"] == "visual_observation"
    legacy = RavenTerminalAnswerMetadata(outcome="model", finish_reason="stop", fallback_status="none")
    assert "observation_kind" not in legacy.model_dump(mode="json", exclude_none=True)
    with pytest.raises(Exception):
        RavenTerminalAnswerMetadata(
            outcome="clarification", finish_reason=None, fallback_status="clarification",
            observation_kind="visual_observation",
        )


@pytest.mark.parametrize("fallback_status", ("none", "reranker_fallback", "rewrite_fallback", "no_context"))
def test_terminal_response_accepts_a_completed_outside_sources_answer(fallback_status) -> None:
    terminal = RavenTerminalAnswerMetadata(
        outcome="outside_sources", finish_reason="stop", fallback_status=fallback_status,
    )
    assert terminal.model_dump(mode="json") == {
        "outcome": "outside_sources", "finish_reason": "stop", "fallback_status": fallback_status,
    }


@pytest.mark.parametrize("invalid", (
    {"finish_reason": None},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
))
def test_terminal_response_refuses_a_broken_outside_sources_answer(invalid) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="outside-sources|visual observation"):
        RavenTerminalAnswerMetadata(
            **({"outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none"} | invalid)
        )


def test_every_legal_answer_budget_configuration_is_accepted_by_the_medmo_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No value legal at the API layer may be rejected downstream.

    ``RAVEN_CHAT_MAX_NEW_TOKENS`` used to validate over 1..2048 while the
    MedMo client refused anything above the 512-token answer reservation, so
    513..2048 passed configuration and then failed at dispatch.  Both layers
    now derive the same ceiling from ``scr.prompt_budget.MAX_ANSWER_TOKENS``,
    which is the completion reservation withheld from the proven serving
    window, so the range cannot drift apart again.

    The downstream client is the live answer client, ``MedMoHttpChatClient``.
    (Until 2026-10-06 this test drove the legacy ``MedMoModalClient``, which
    was deleted with the legacy RAG controller path that alone constructed
    it.)  Every legal value must reach the gateway payload unchanged.
    """

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)

    settings = _chat_settings()
    # The configuration layer now stops exactly where the client stops.
    with pytest.raises(raven_chat_service.ServiceConfigurationError, match="64\\.\\.512"):
        replace(settings, max_new_tokens=MAX_ANSWER_TOKENS + 1).validate()
    with pytest.raises(raven_chat_service.ServiceConfigurationError):
        replace(settings, max_new_tokens=2048).validate()
    # M4.10 (D1): the floor is MIN_ANSWER_TOKENS; a cap of 1 used to be legal
    # and ended every answer at ``finish_reason=length``.
    for too_small in (0, 1, MIN_ANSWER_TOKENS - 1):
        with pytest.raises(raven_chat_service.ServiceConfigurationError, match="64\\.\\.512") as refused:
            replace(settings, max_new_tokens=too_small).validate()
        assert f"minimum is {MIN_ANSWER_TOKENS}" in str(refused.value)

    legal = (MIN_ANSWER_TOKENS, MIN_ANSWER_TOKENS + 1, MAX_ANSWER_TOKENS - 1, MAX_ANSWER_TOKENS)
    forwarded: list[int] = []

    async def scenario() -> None:
        for value in legal:
            # Legal at the API layer, so it must be validated and dispatched
            # by the client rather than refused.
            configured = replace(settings, max_new_tokens=value)
            configured.validate()
            client = MedMoHttpChatClient(configured)

            async def capture(*, payload, **_kwargs):
                forwarded.append(payload["max_tokens"])
                return raven_chat_service.ModelAnswer(text="answer")

            client._completion = capture  # type: ignore[method-assign]
            try:
                answer = await client.generate(
                    user_id="student@example.invalid", chat_id=uuid4(),
                    messages=[ChatMessage(role="user", content="synthetic question")],
                )
            finally:
                await client.close()
            assert answer.text == "answer"

    asyncio.run(scenario())
    assert forwarded == list(legal)

    # The budget still fits the proven window at the new maximum, and the
    # input capacity was not enlarged by reconciling the range (no-raise rule).
    assert (
        input_token_capacity(max_answer_tokens=MAX_ANSWER_TOKENS) + MAX_ANSWER_TOKENS
        <= SERVING_CONTEXT_TOKENS
    )
    assert input_token_capacity() == SERVING_CONTEXT_TOKENS - MAX_ANSWER_TOKENS - 128


def test_a_lower_answer_cap_never_changes_the_prompt_reservation() -> None:
    """M4.10 (D3): the cap shapes the completion, never the prompt context.

    The reservation withheld from the window is ``MAX_ANSWER_TOKENS`` whatever
    ``RAVEN_CHAT_MAX_NEW_TOKENS`` says, so an evaluation arm that lowers the
    cap compares answers built on the same prompt.  The job service passes
    ``max(assembler reservation, cap)`` to the image budget; that this stays
    ``MAX_ANSWER_TOKENS`` for every lower cap is pinned by
    ``test_raven_job_service.py::test_structured_image_only_observation_uses_budgeted_json_contract``.
    """
    import inspect

    from scr.stores.library.retrieval_context import NativeLibraryContextAssembler

    assembler_default = inspect.signature(NativeLibraryContextAssembler.__init__).parameters[
        "max_answer_tokens"
    ].default
    # The library assembler's own reservation is never below the API one, so
    # no legal cap can raise ``max(reservation, cap)`` either.
    assert assembler_default >= MAX_ANSWER_TOKENS
    settings = _chat_settings()
    capacities = set()
    reservations = set()
    for cap in (64, 256, 512):
        configured = replace(settings, max_new_tokens=cap)
        configured.validate()
        reservations.add(max(MAX_ANSWER_TOKENS, configured.max_new_tokens))
        assert max(assembler_default, configured.max_new_tokens) == assembler_default
        capacities.add(input_token_capacity())
    assert reservations == {MAX_ANSWER_TOKENS}
    assert capacities == {SERVING_CONTEXT_TOKENS - MAX_ANSWER_TOKENS - TEMPLATE_OVERHEAD_TOKENS}


# ---------------------------------------------------------------------------
# Ledger category per completion kind (first-question fixes, 2026-10-11).
# The first real question reserved three full-price ``answer`` units: the
# answer, its summary and its title.  Title and summary are conversation
# metadata and are now priced under ``auxiliary``; the answer stays ``answer``.
# The real ledger decides (an approved throwaway envelope); the transport is a
# MockTransport, so nothing leaves the process.
# ---------------------------------------------------------------------------


def _categorised_client(tmp_path, monkeypatch) -> tuple[MedMoHttpChatClient, object]:
    envelope = approved_test_envelope(
        tmp_path / "category-ledger",
        limits={"answer": 5, "auxiliary": 5, "embedding": 0, "rerank": 0},
        rates={"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))
    key = ServiceKey(key_id="api-gateway-a", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"g" * 32)
    auth = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "model": "medmo-test",
            "choices": [{"message": {"content": "Synthetic metadata"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })

    client = MedMoHttpChatClient(
        _chat_settings(), http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), service_auth_settings=auth
    )
    return client, envelope


def _categories(envelope) -> dict[str, int]:
    from scr.model_cost_ledger import ledger_state

    return dict(ledger_state(envelope).units_by_category)


def test_title_and_summary_completions_are_priced_as_auxiliary_and_the_answer_as_answer(tmp_path, monkeypatch) -> None:
    client, envelope = _categorised_client(tmp_path, monkeypatch)
    messages = [ChatMessage(role="user", content="Synthetic question")]
    try:
        asyncio.run(client._generate(messages=messages, invocation=None))
        assert _categories(envelope) == {"answer": 1, "auxiliary": 0, "embedding": 0, "rerank": 0}
        asyncio.run(client.complete_metadata(messages=messages, max_tokens=32))
        asyncio.run(client.summarize(messages=messages, max_tokens=32))
    finally:
        asyncio.run(client.close())
    assert _categories(envelope) == {"answer": 1, "auxiliary": 2, "embedding": 0, "rerank": 0}


@pytest.mark.parametrize(("kind", "category", "accepted"), [
    ("answer", "answer", True), ("title", "auxiliary", True), ("summary", "auxiliary", True),
    ("answer", "auxiliary", False), ("title", "answer", False), ("summary", "answer", False),
    ("answer", "embedding", False), ("query_rewrite", "auxiliary", False),
])
def test_a_completion_category_must_match_its_model_run_kind(kind, category, accepted) -> None:
    """An answer can never be priced as auxiliary work, whatever the call site."""

    from types import SimpleNamespace

    from scr.integrations.raven_chat_service import _require_completion_ledger_category

    invocation = SimpleNamespace(kind=kind)
    if accepted:
        _require_completion_ledger_category(category, invocation)
    else:
        with pytest.raises(ValueError):
            _require_completion_ledger_category(category, invocation)


def test_a_mismatched_category_is_refused_before_admission_and_reservation(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    client, envelope = _categorised_client(tmp_path, monkeypatch)
    try:
        with pytest.raises(ValueError, match="does not match"):
            asyncio.run(client._completion(
                payload={"model": "m", "messages": [], "max_tokens": 1}, timeout_seconds=1.0,
                invocation=SimpleNamespace(kind="answer"), maximum_bytes=64, ledger_category="auxiliary",
            ))
    finally:
        asyncio.run(client.close())
    assert _categories(envelope) == {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0}
