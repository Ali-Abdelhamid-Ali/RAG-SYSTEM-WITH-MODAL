from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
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

    monkeypatch.setattr(main, "SafeStageTimer", _Timer)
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
    assert canonical.headers["X-Request-ID"] == "trace-1234"
    assert unknown.headers["X-Request-ID"] != "trace.bad"
    assert events == [
        ("begin", {"stage": "response_headers", "trace_id": "trace-1234", "source_id": "GET_chat_messages"}),
        ("end", {"source_id": "GET_chat_messages", "http_status": 200, "outcome": "success"}),
        ("begin", {"stage": "response_headers", "trace_id": unknown.headers["X-Request-ID"], "source_id": "GET_unknown"}),
        ("end", {"source_id": "GET_unknown", "http_status": 401, "outcome": "failure"}),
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
