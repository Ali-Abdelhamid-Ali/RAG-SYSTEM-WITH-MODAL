from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
import pytest

import scr.main as main
from scr.main import _documentation_urls, _request_route_label, create_app


def test_documentation_is_disabled_when_auth_environment_is_unset(monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", raising=False)

    assert _documentation_urls() == {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }
    app = create_app()
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None


def test_documentation_is_available_only_for_explicit_isolated_environment(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")

    assert _documentation_urls() == {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }
    app = create_app()
    assert app.docs_url == "/docs"
    assert app.redoc_url == "/redoc"
    assert app.openapi_url == "/openapi.json"


def test_request_route_labels_are_fixed_and_never_include_dynamic_path_segments() -> None:
    assert _request_route_label("/v1/chats/student-owned-uuid/messages") == "chat_messages"
    assert _request_route_label("/v1/chats/student-owned-uuid/messages/answer/feedback") == "chat_feedback"
    assert _request_route_label("/unlisted/student-or-secret") == "unknown"


def test_request_observability_uses_safe_route_labels_and_a_validated_trace_id(monkeypatch) -> None:
    events: list[tuple[str, dict[str, object]]] = []

    class _Timer:
        @classmethod
        def begin(cls, stage: str, /, *, trace_id: str | None = None, **fields):
            events.append(("begin", {"stage": stage, "trace_id": trace_id, **fields}))
            return cls()

        def end(self, **fields):
            events.append(("end", fields))
            return True

        def fail(self, error, **fields):
            events.append(("failure", {"error_type": type(error).__name__, **fields}))
            return True

    class _Span:
        trace_id = "b" * 32

        def mark_error(self, error):
            events.append(("span_error", {"error_type": type(error).__name__}))

        def end(self):
            events.append(("span_end", {}))

    monkeypatch.setattr(main, "SafeStageTimer", _Timer)
    monkeypatch.setattr(main, "start_observability_span", lambda *_args, **_fields: _Span())
    app = FastAPI()
    app.add_middleware(main.RequestObservabilityMiddleware)

    @app.get("/v1/chats/{chat_id}/messages")
    async def messages(chat_id: str):
        return {"ok": True}

    @app.get("/unlisted/{opaque}")
    async def unlisted(opaque: str):
        return JSONResponse({"ok": False}, status_code=401)

    with TestClient(app) as client:
        canonical = client.get("/v1/chats/student-private-id/messages", headers={"X-Request-ID": "trace-1234"})
        unknown = client.get("/unlisted/student-private-id", headers={"X-Request-ID": "trace.bad"})
    assert canonical.headers["X-Request-ID"] != "trace-1234"
    assert unknown.headers["X-Request-ID"] != "trace.bad"
    assert events == [
        ("begin", {"stage": "http_request", "trace_id": "b" * 32, "request_id": canonical.headers["X-Request-ID"], "source_id": "GET_chat_messages"}),
        ("end", {"source_id": "GET_chat_messages", "http_status": 200, "outcome": "success"}),
        ("span_end", {}),
        ("begin", {"stage": "http_request", "trace_id": "b" * 32, "request_id": unknown.headers["X-Request-ID"], "source_id": "GET_unknown"}),
        ("end", {"source_id": "GET_unknown", "http_status": 401, "outcome": "failure"}),
        ("span_error", {"error_type": "RuntimeError"}),
        ("span_end", {}),
    ]


def test_lifespan_cleanup_attempts_every_resource_after_one_close_failure(monkeypatch) -> None:
    calls: list[str] = []

    async def failing_auth_close(app: FastAPI) -> None:
        calls.append("service_auth")
        raise RuntimeError("auth close failed")

    class _Resource:
        def __init__(self, name: str) -> None:
            self._name = name

        async def close(self) -> None:
            calls.append(self._name)

    monkeypatch.setattr(main, "close_service_auth", failing_auth_close)

    with pytest.raises(RuntimeError, match="auth close failed"):
        asyncio.run(
            main._close_lifespan_resources(
                FastAPI(),
                stream_store=_Resource("stream_store"),
                local_resources=(_Resource("local_llm"), _Resource("local_leases")),
                resources=(_Resource("raven_llm"), _Resource("raven_leases")),
                preserve_error=None,
            )
        )

    assert calls == [
        "service_auth",
        "stream_store",
        "local_llm",
        "local_leases",
        "raven_llm",
        "raven_leases",
    ]


def test_lifespan_preserves_body_error_while_closing_every_acquired_resource(monkeypatch) -> None:
    calls: list[str] = []

    class _Resource:
        def __init__(self, name: str, *, fails: bool = False) -> None:
            self._name = name
            self._fails = fails

        async def close(self) -> None:
            calls.append(self._name)
            if self._fails:
                raise RuntimeError(f"{self._name} close failed")

    async def close_auth(_app: FastAPI) -> None:
        calls.append("service_auth")

    async def initialize_auth(app: FastAPI) -> None:
        app.state.raven_service_auth_settings = SimpleNamespace(mode="development")

    monkeypatch.setattr(main, "configure_safe_namespace_logging", lambda *_names: None)
    monkeypatch.setattr(main.RavenStreamSettings, "from_environment", lambda: SimpleNamespace(enabled=False))
    monkeypatch.setattr(main, "initialize_service_auth", initialize_auth)
    monkeypatch.setattr(main, "close_service_auth", close_auth)
    monkeypatch.setattr(main, "initialize_raven_chat_service", lambda _app: (_Resource("raven_llm"), _Resource("raven_leases")))
    monkeypatch.setattr(main, "initialize_rag_services", lambda _app: None)
    monkeypatch.setattr(main, "initialize_local_dev_chat", lambda _app: (_Resource("local_llm", fails=True), _Resource("local_leases")))

    async def run() -> None:
        async with main._lifespan(FastAPI()):
            raise ValueError("body failed")

    with pytest.raises(ValueError, match="body failed"):
        asyncio.run(run())
    assert calls == ["service_auth", "local_llm", "local_leases", "raven_llm", "raven_leases"]


def test_lifespan_cleanup_preserves_cancellation_after_attempting_remaining_resources(monkeypatch) -> None:
    calls: list[str] = []

    async def cancelled_auth_close(_app: FastAPI) -> None:
        calls.append("service_auth")
        raise asyncio.CancelledError

    class _Resource:
        async def close(self) -> None:
            calls.append("stream_store")

    monkeypatch.setattr(main, "close_service_auth", cancelled_auth_close)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            main._close_lifespan_resources(
                FastAPI(),
                stream_store=_Resource(),
                local_resources=None,
                resources=None,
                preserve_error=None,
            )
        )
    assert calls == ["service_auth", "stream_store"]


def test_request_timer_ends_at_final_body_before_background_work(monkeypatch) -> None:
    observed: list[bool] = []
    background_done = False

    class _Timer:
        @classmethod
        def begin(cls, *_args, **_kwargs):
            return cls()

        def end(self, **_fields):
            observed.append(background_done)
            return True

        def fail(self, *_args, **_kwargs):
            return True

    class _Span:
        trace_id = "c" * 32
        def mark_error(self, _error): pass
        def end(self): pass

    monkeypatch.setattr(main, "SafeStageTimer", _Timer)
    monkeypatch.setattr(main, "start_observability_span", lambda *_args, **_kwargs: _Span())

    async def app(_scope, _receive, send):
        nonlocal background_done
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        await asyncio.sleep(0)
        background_done = True

    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(main.RequestObservabilityMiddleware(app)({"type": "http", "method": "GET", "path": "/v1/health/chat/live", "headers": []}, receive, send))
    assert observed == [False]
    assert background_done is True
    assert any(item["type"] == "http.response.body" for item in sent)


@pytest.mark.parametrize("asgi_spec", ["2.0", "2.4"])
def test_pure_asgi_middleware_finishes_streaming_response_without_cross_task_context_error(asgi_spec: str) -> None:
    async def chunks():
        yield b"first"
        await asyncio.sleep(0)
        yield b"last"

    response = StreamingResponse(chunks(), media_type="text/plain")
    completed = asyncio.Event()
    first_request = True
    sent: list[dict] = []

    async def receive():
        nonlocal first_request
        if first_request:
            first_request = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await completed.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message.get("type") == "http.response.body" and not message.get("more_body", False):
            completed.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": asgi_spec},
        "method": "GET",
        "path": "/v1/health/chat/live",
        "headers": [],
    }
    asyncio.run(main.RequestObservabilityMiddleware(response)(scope, receive, send))

    assert b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body") == b"firstlast"


def test_pure_asgi_middleware_records_send_failure_without_raw_exception(monkeypatch) -> None:
    events: list[dict[str, object]] = []

    class _Timer:
        @classmethod
        def begin(cls, *_args, **_kwargs):
            return cls()

        def end(self, **fields):
            events.append({"terminal": "end", **fields})
            return True

        def fail(self, error, **fields):
            events.append({"terminal": "fail", "error_type": type(error).__name__, **fields})
            return True

    class _Span:
        trace_id = "d" * 32
        def mark_error(self, error):
            events.append({"span_error": type(error).__name__})
        def end(self):
            events.append({"span_end": True})

    monkeypatch.setattr(main, "SafeStageTimer", _Timer)
    monkeypatch.setattr(main, "start_observability_span", lambda *_args, **_kwargs: _Span())

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private answer", "more_body": False})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def broken_send(message):
        if message.get("type") == "http.response.body":
            raise OSError("private response and URL=https://secret.invalid")

    with pytest.raises(OSError):
        asyncio.run(main.RequestObservabilityMiddleware(app)({"type": "http", "method": "GET", "path": "/v1/health/chat/live", "headers": []}, receive, broken_send))

    assert any(event.get("error_type") == "OSError" for event in events)
    assert "private" not in repr(events) and "https" not in repr(events)


def test_observability_span_failures_never_override_a_valid_response(monkeypatch) -> None:
    class _Timer:
        @classmethod
        def begin(cls, *_args, **_kwargs):
            return cls()
        def end(self, **_fields):
            return True
        def fail(self, *_args, **_fields):
            return True

    class _BrokenSpan:
        trace_id = "e" * 32
        def mark_error(self, _error):
            raise RuntimeError("private span failure")
        def end(self):
            raise RuntimeError("private end failure")

    monkeypatch.setattr(main, "SafeStageTimer", _Timer)
    monkeypatch.setattr(main, "start_observability_span", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("start failed")))

    async def app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 500, "headers": []})
        await send({"type": "http.response.body", "body": b"safe", "more_body": False})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []
    async def send(message):
        sent.append(message)

    asyncio.run(main.RequestObservabilityMiddleware(app)({"type": "http", "method": "GET", "path": "/v1/health/chat/live", "headers": []}, receive, send))
    assert sent[-1]["body"] == b"safe"
