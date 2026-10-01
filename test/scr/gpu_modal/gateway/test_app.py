from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import (
    MEDMO_MODEL,
    _authenticated_api_key_id,
    _timed_upstream_stream,
    create_app,
)
from scr.gpu_modal.gateway.config import GatewaySettings


def _gateway_settings() -> GatewaySettings:
    key = "a" * 32
    return GatewaySettings(
        api_key=key,
        api_keys=(key,),
        modal_proxy_token="modal-proxy-token",
        medmo_url="https://medmo.example.invalid",
        embedding_url="https://embedding.example.invalid",
        reranker_url="https://reranker.example.invalid",
    )


def _auth_headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + "a" * 32}


class _ByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, error: Exception | None = None) -> None:
        self._chunks = chunks
        self._error = error
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def aclose(self) -> None:
        self.closed = True


class _RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(request)
        assert isinstance(outcome, httpx.Response)
        outcome.request = request
        return outcome


def test_gateway_authentication_rejects_non_ascii_and_oversized_values_without_throwing() -> None:
    keys = ("a" * 32,)

    assert _authenticated_api_key_id(["Bearer café"], keys) is None
    assert _authenticated_api_key_id(["Bearer " + "a" * 1025], keys) is None


def test_gateway_authentication_rejects_multiple_authorization_headers() -> None:
    key = "a" * 32

    assert _authenticated_api_key_id([f"Bearer {key}", f"Bearer {key}"], (key,)) is None


def test_gateway_authentication_accepts_one_valid_bearer_key_without_exposing_it() -> None:
    key = "a" * 32

    key_id = _authenticated_api_key_id([f"Bearer {key}"], (key,))

    assert key_id is not None
    assert key not in key_id


def test_gateway_health_returns_401_for_missing_or_invalid_bearer_without_reaching_modal() -> None:
    with TestClient(create_app(_gateway_settings())) as client:
        missing = client.get("/health")
        invalid = client.get("/health", headers={"Authorization": "Bearer " + "b" * 32})

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"


def test_gateway_accepts_traceparent_only_after_bearer_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller cannot create trace context before its API key is accepted."""
    import scr.gpu_modal.gateway.app as gateway_app

    created: list[tuple[str, str | None, dict[str, object]]] = []
    ended: list[BaseException | None] = []

    class _Span:
        def end(self, error: BaseException | None = None) -> None:
            ended.append(error)

    def start(name: str, *, traceparent: str | None = None, **fields: object) -> _Span:
        created.append((name, traceparent, fields))
        return _Span()

    monkeypatch.setattr(gateway_app, "start_observability_span", start)
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    with TestClient(create_app(_gateway_settings())) as client:
        rejected = client.get("/health", headers={"traceparent": traceparent})
        accepted = client.get("/health", headers={**_auth_headers(), "traceparent": traceparent})

    assert rejected.status_code == 401
    assert accepted.status_code == 200
    assert created == [("gateway_request", traceparent, {"request_id": accepted.headers["x-request-id"]})]
    assert ended == [None]


def test_gateway_marks_handled_authenticated_http_failure_on_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """A validation 400 is a failed request even though FastAPI handles it."""
    import scr.gpu_modal.gateway.app as gateway_app

    ended: list[BaseException | None] = []

    class _Span:
        def end(self, error: BaseException | None = None) -> None:
            ended.append(error)

    monkeypatch.setattr(gateway_app, "start_observability_span", lambda *_args, **_kwargs: _Span())
    with TestClient(create_app(_gateway_settings())) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"model": "wrong-model", "messages": []},
        )

    assert response.status_code == 400
    assert len(ended) == 1
    assert type(ended[0]).__name__ == "_GatewayHttpFailure"


def test_gateway_stream_keeps_authenticated_trace_context_until_transport_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pure ASGI wrapper owns the span until the complete streaming body exits."""
    import scr.gpu_modal.gateway.app as gateway_app

    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    stream = _ByteStream([b"data: [DONE]\n\n"])
    transport = _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream),
    ])
    ended_after_close: list[bool] = []
    emitted: list[tuple[str, dict[str, object]]] = []

    class _Span:
        def end(self, _error: BaseException | None = None) -> None:
            ended_after_close.append(stream.closed)

    monkeypatch.setattr(gateway_app, "start_observability_span", lambda *_args, **_kwargs: _Span())
    monkeypatch.setattr(gateway_app, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)

    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={**_auth_headers(), "traceparent": traceparent},
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        )

    assert response.status_code == 200
    assert response.content == b"data: [DONE]\n\n"
    assert ended_after_close == [True]
    assert any(event == "stage_end" and fields.get("stage") == "stream_closed" for event, fields in emitted)


def test_gateway_stream_metrics_inherit_authenticated_trace_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admission and stream-close records share the accepted W3C trace ID."""
    import scr.gpu_modal.gateway.app as gateway_app

    trace_id = "fedcba9876543210fedcba9876543210"
    traceparent = f"00-{trace_id}-0123456789abcdef-01"
    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(gateway_app, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)
    transport = _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_ByteStream([b"data: [DONE]\n\n"])),
    ])

    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={**_auth_headers(), "traceparent": traceparent},
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        )

    assert response.status_code == 200
    stages = [
        fields for event, fields in emitted
        if event == "stage_end" and fields.get("stage") in {"admission", "stream_closed"}
    ]
    assert {fields.get("stage") for fields in stages} == {"admission", "stream_closed"}
    assert all(fields.get("trace_id") == trace_id for fields in stages)


def test_authenticated_chat_body_limit_rejects_before_any_readiness_or_generation_dispatch() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=32)
    transport = _RecordingTransport([])
    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            content=b'{"messages":[{"role":"user","content":"body exceeds the small test limit"}]}',
        )

    assert response.status_code == 413
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert transport.requests == []


def test_readiness_retries_only_its_get_probe_and_never_reposts_a_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("scr.gpu_modal.gateway.app.asyncio.sleep", no_sleep)
    transport = _RecordingTransport(
        [
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(503, json={"error": "upstream generation uncertain"}),
        ]
    )
    settings = replace(
        _gateway_settings(),
        cold_start_retry_budget_seconds=10,
        cold_start_retry_max_attempts=2,
    )

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}]},
        )

    assert response.status_code == 503
    assert [(request.method, request.url.path) for request in transport.requests] == [
        ("GET", "/health"),
        ("GET", "/health"),
        ("POST", "/v1/chat/completions"),
    ]


def test_readiness_terminal_failure_logs_bounded_attempt_and_status_evidence_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[tuple[str, tuple[object, ...]]] = []
    monkeypatch.setattr(gateway_app.LOGGER, "info", lambda template, *args: emitted.append((template, args)))
    transport = _RecordingTransport([httpx.Response(503, json={"status": "warming"})])
    settings = replace(
        _gateway_settings(),
        cold_start_retry_budget_seconds=10,
        cold_start_retry_max_attempts=1,
    )

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}]},
        )

    assert response.status_code == 503
    assert [(request.method, request.url.path) for request in transport.requests] == [("GET", "/health")]
    readiness = next(item for item in emitted if item[0].startswith("gateway_medmo_readiness") and "outcome=not_dispatched" in item[0])
    assert readiness[1][3] == 1
    assert isinstance(readiness[1][4], int)
    assert readiness[1][5:] == (503, "none")
    assert "warming" not in repr(readiness)


def test_streamed_sse_bytes_are_relayed_exactly_and_admission_is_released_after_consumer_close() -> None:
    chunks = [b"data: {\"delta\":\"A\"}\n\n", b"data: [DONE]\n\n"]
    stream = _ByteStream(chunks)
    transport = _RecordingTransport(
        [
            httpx.Response(200, json={"status": "ready"}),
            lambda request: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}),
        ]
    )
    settings = replace(_gateway_settings(), max_inflight_requests=1, max_inflight_chat=1)
    app = create_app(settings, transport=transport)

    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        ) as response:
            assert response.status_code == 200
            assert response.read() == b"".join(chunks)
        assert app.state.global_limit._value == 1
        assert app.state.service_limits[MEDMO_MODEL]._value == 1

    assert stream.closed is True


def test_stream_transport_error_releases_admission_without_inserting_or_retrying_content() -> None:
    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        stream = _ByteStream([b"data: partial\n\n"], error=httpx.ReadError("synthetic read failure"))
        upstream = httpx.Response(200, stream=stream)
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-test",
            stream_started=0.0,
        )
        assert await anext(relay) == b"data: partial\n\n"
        with pytest.raises(httpx.ReadError):
            await anext(relay)
        assert semaphore._value == 1
        assert stream.closed is True

    asyncio.run(scenario())


def test_signed_gateway_accepts_one_rfc9421_request_and_rejects_its_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The real ASGI gateway receives exact signed bytes; bearer is not a fallback."""
    import base64
    import json
    import os

    from raven_service_auth import service_auth
    from scr.gpu_modal.gateway import service_auth as gateway_auth

    keyring = tmp_path / "gateway-keyring.json"
    keyring.write_text(json.dumps([{
        "key_id": "api-gateway", "purpose": "gateway", "site": "raven.localhost",
        "secret": base64.b64encode(b"k" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]), encoding="utf-8")
    os.chmod(keyring, 0o600)
    for name, value in {
        "RAVEN_SERVICE_AUTH_MODE": "signed",
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated",
        "RAVEN_SERVICE_AUTH_AUTHORITY": "testserver",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE": str(keyring),
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL": "redis://replay.invalid:6379/0",
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP": "true",
    }.items():
        monkeypatch.setenv(name, value)

    consumed: set[str] = set()

    class ReplayStore:
        @classmethod
        def from_url(cls, _url: str):
            return cls()

        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            assert ttl_seconds == 420
            if key in consumed:
                return False
            consumed.add(key)
            return True

        async def verify_durable_configuration(self) -> None:
            return None

        async def close(self) -> None:
            return None

    monkeypatch.setattr(gateway_auth.service_auth, "RedisReplayStore", ReplayStore)
    auth_settings = service_auth.ServiceAuthSettings.from_environment()
    headers = service_auth.sign_http_request(
        service_auth.ServiceAuthRequest(
            method="GET", scheme="http", authority="testserver", path="/health", query="", headers={}, body=b"",
        ),
        key=auth_settings.signing_key(purpose=service_auth.ServicePurpose.GATEWAY, site="raven.localhost"),
        owner_user_id=None, channel_id=None, nonce="a" * 24,
    )
    from dataclasses import replace

    settings = replace(
        _gateway_settings(), service_auth_mode="signed", environment="isolated", service_auth_site="raven.localhost",
    )
    with TestClient(create_app(settings)) as client:
        accepted = client.get("/health", headers=headers)
        replayed = client.get("/health", headers=headers)
        bearer_only = client.get("/health", headers={"Authorization": "Bearer " + "a" * 32})

    assert accepted.status_code == 200
    assert replayed.status_code == 401
    assert bearer_only.status_code == 401


def _captured_gateway_logs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture formatted gateway records without allowing stream content into them."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[str] = []

    def capture(template: str, *args: object) -> None:
        emitted.append(template % args if args else template)

    monkeypatch.setattr(gateway_app.LOGGER, "info", capture)
    return emitted


def _captured_gateway_metrics(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """Capture the structured records before formatter filtering for assertions."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        gateway_app,
        "log_metric",
        lambda event, **fields: emitted.append((event, fields)) or True,
    )
    return emitted


def test_timed_stream_logs_first_byte_and_clean_terminal_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean upstream stream reports transport timings and byte totals only."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((10.125, 10.750))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))
    private_chunks = [b"data: private student text\n\n", b"data: [DONE]\n\n"]
    stream = _ByteStream(private_chunks)
    upstream = httpx.Response(200, stream=stream)

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-success",
            stream_started=10.0,
        )
        assert [chunk async for chunk in relay] == private_chunks
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()

    asyncio.run(scenario())

    first_byte = next(line for line in emitted if line.startswith("gateway_stream_first_raw_byte"))
    closed = next(line for line in emitted if line.startswith("gateway_stream_closed"))
    assert "request_id=gateway-stream-success" in first_byte
    assert "first_raw_byte_elapsed_ms=125" in first_byte
    assert "transport_result=closed" in closed
    assert "stream_elapsed_ms=750" in closed
    assert f"stream_bytes={sum(map(len, private_chunks))}" in closed
    assert "stream_chunks=2" in closed
    assert "private student text" not in "\n".join(emitted)
    first_metric = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "first_transport_byte"
    )
    closed_metric = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "stream_closed"
    )
    assert first_metric == {
        "stage": "first_transport_byte", "trace_id": "gateway-stream-success",
        "request_id": "gateway-stream-success", "provider": "gateway",
        "bytes_received": len(private_chunks[0]), "chunk_count": 1,
        "outcome": "success", "duration_ms": 125,
    }
    assert closed_metric == {
        "stage": "stream_closed", "trace_id": "gateway-stream-success",
        "request_id": "gateway-stream-success", "provider": "gateway",
        "duration_ms": 750, "bytes_received": sum(map(len, private_chunks)),
        "chunk_count": 2, "transport_result": "closed", "error_class": None,
        "outcome": "success",
    }
    assert "private student text" not in repr(metrics)
    assert stream.closed is True


def test_timed_stream_logs_error_terminal_without_stream_content_or_error_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport failure retains its safe class and releases the admission slot."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((20.020, 20.030))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))
    stream = _ByteStream([b"data: confidential response\n\n"], error=httpx.ReadError("https://secret.invalid/?token=hidden"))
    upstream = httpx.Response(200, stream=stream)

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-error",
            stream_started=20.0,
        )
        assert await anext(relay) == b"data: confidential response\n\n"
        with pytest.raises(httpx.ReadError):
            await anext(relay)
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()

    asyncio.run(scenario())

    closed = next(line for line in emitted if line.startswith("gateway_stream_closed"))
    assert "transport_result=stream_error" in closed
    assert "request_id=gateway-stream-error" in closed
    assert "stream_elapsed_ms=30" in closed
    assert "error_class=ReadError" in closed
    assert len([line for line in emitted if line.startswith("gateway_stream_closed")]) == 1
    assert "confidential response" not in "\n".join(emitted)
    assert "secret.invalid" not in "\n".join(emitted)
    assert "token=hidden" not in "\n".join(emitted)
    terminal = next(
        fields for event, fields in metrics
        if event == "stage_failure" and fields.get("stage") == "stream_closed"
    )
    assert terminal["request_id"] == "gateway-stream-error"
    assert terminal["duration_ms"] == 30
    assert terminal["transport_result"] == "stream_error"
    assert terminal["error_class"] == "ReadError"
    assert sum(fields.get("stage") == "stream_closed" for _, fields in metrics) == 1
    assert "confidential response" not in repr(metrics)
    assert "secret.invalid" not in repr(metrics)
    assert "token=hidden" not in repr(metrics)
    assert stream.closed is True


def test_timed_stream_logs_client_cancellation_and_releases_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling a waiting consumer is terminal, observable, and non-leaking."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((30.045,))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))

    class _BlockingStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.closed = False

        async def __aiter__(self):
            self.started.set()
            await asyncio.Event().wait()
            yield b"unreachable"

        async def aclose(self) -> None:
            self.closed = True

    async def scenario() -> _BlockingStream:
        stream = _BlockingStream()
        upstream = httpx.Response(200, stream=stream)
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-cancel",
            stream_started=30.0,
        )
        waiter = asyncio.create_task(anext(relay))
        await stream.started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()
        return stream

    stream = asyncio.run(scenario())

    closed = next(line for line in emitted if line.startswith("gateway_stream_closed"))
    assert "transport_result=consumer_closed" in closed
    assert "request_id=gateway-stream-cancel" in closed
    assert "stream_elapsed_ms=45" in closed
    assert "first_raw_byte_elapsed_ms=none" in closed
    assert "stream_bytes=0" in closed
    assert "stream_chunks=0" in closed
    assert len([line for line in emitted if line.startswith("gateway_stream_closed")]) == 1
    terminal = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "stream_closed"
    )
    assert terminal["request_id"] == "gateway-stream-cancel"
    assert terminal["duration_ms"] == 45
    assert terminal["transport_result"] == "consumer_closed"
    assert terminal["outcome"] == "cancelled"
    assert sum(fields.get("stage") == "stream_closed" for _, fields in metrics) == 1
    assert stream.closed is True
