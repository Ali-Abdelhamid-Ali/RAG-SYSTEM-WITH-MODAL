from __future__ import annotations

import asyncio
import re as _re
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.openapi.utils import get_openapi
from fastapi.testclient import TestClient
import pytest

import scr.main as main
from scr.integrations.service_auth import _route_policy
from scr.main import _documentation_urls, _install_openapi_metadata, _render_openapi_for_runtime, _request_route_label, create_app
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose


@pytest.fixture(autouse=True)
def _mount_the_legacy_bridge_routes(monkeypatch) -> None:
    """WS4: the retired bridge's operations are off by default.

    The composition tests below pin the whole rendered surface, those
    operations included, so they mount them explicitly.  The default (off) is
    pinned by the ``test_ws4_*`` tests at the end of this file, which delete
    the variable first.
    """

    monkeypatch.setenv("LEGACY_BRIDGE_ROUTES_ENABLED", "true")
    # ``rest`` is the default since WS4; these lifespan tests compose the
    # bridge adapters, so they name that mode.
    monkeypatch.setenv("RAVEN_INTEGRATION_MODE", "legacy_bridge")


def test_library_hybrid_switch_defaults_to_dense_and_rejects_ambiguous_values(monkeypatch) -> None:
    monkeypatch.delenv("RAVEN_LIBRARY_HYBRID_ENABLED", raising=False)
    assert main._library_hybrid_enabled() is False
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    assert main._library_hybrid_enabled() is True
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "1")
    with pytest.raises(RuntimeError, match="must be true or false"):
        main._library_hybrid_enabled()


def test_library_search_initialization_checks_the_hybrid_readiness_only(monkeypatch) -> None:
    calls: list[str] = []

    class _Store:
        def __init__(self, *, settings):
            assert settings.hnsw_m == 16  # D3: the typed settings, read once here
            calls.append("store")

    class _Embedder:
        def __init__(self, *, service_auth_settings):
            assert service_auth_settings == "settings"
            calls.append("embedder")

    class _Readiness:
        def __init__(self, *, qdrant, embedder):
            assert isinstance(qdrant, _Store)
            assert isinstance(embedder, _Embedder)
            calls.append("readiness")
        def check_ready(self): calls.append("check_ready")
        def close(self): calls.append("close_readiness")

    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setattr(main, "LibraryHybridQdrantStore", _Store)
    monkeypatch.setattr(main, "ModalBGEHybridEmbeddingProvider", _Embedder)
    monkeypatch.setattr(main, "HybridLibraryPipelineReadiness", _Readiness)
    readiness = main._initialize_library_search_pipeline("settings")

    # The API builds readiness only: the answer path builds its own search
    # pipeline in the job dispatcher.  The dense-v1 readiness is gone (D1).
    assert isinstance(readiness, _Readiness)
    assert not hasattr(main, "_LibraryProfileReadiness") and not hasattr(main, "LibraryQdrantStore")
    assert calls == ["store", "embedder", "readiness", "check_ready"]


def test_library_search_initialization_refuses_without_the_hybrid_gate(monkeypatch) -> None:
    class _UnexpectedHybrid:
        def __init__(self, *args, **kwargs):
            raise AssertionError("nothing is constructed without the hybrid gate")

    monkeypatch.delenv("RAVEN_LIBRARY_HYBRID_ENABLED", raising=False)
    monkeypatch.setattr(main, "LibraryHybridQdrantStore", _UnexpectedHybrid)
    monkeypatch.setattr(main, "ModalBGEHybridEmbeddingProvider", _UnexpectedHybrid)
    monkeypatch.setattr(main, "HybridLibraryPipelineReadiness", _UnexpectedHybrid)
    with pytest.raises(RuntimeError, match="only hybrid-v1"):
        main._initialize_library_search_pipeline("settings")


def test_a_failed_hybrid_readiness_closes_what_it_opened(monkeypatch) -> None:
    closed: list[str] = []

    class _Readiness:
        def __init__(self, **_kwargs): pass
        def check_ready(self): raise RuntimeError("hybrid Qdrant collections are not provisioned")
        def close(self): closed.append("readiness")

    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setattr(main, "LibraryHybridQdrantStore", lambda **_: object())
    monkeypatch.setattr(main, "ModalBGEHybridEmbeddingProvider", lambda **_: object())
    monkeypatch.setattr(main, "HybridLibraryPipelineReadiness", _Readiness)
    with pytest.raises(RuntimeError, match="not provisioned"):
        main._initialize_library_search_pipeline("settings")
    assert closed == ["readiness"]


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
    # Resolved, not shallow.  A shallow ``{route.path for route in app.routes}``
    # here is *measured empty* -- FastAPI 0.142 defers ``include_router``, so
    # with the documentation routes absent this application's ``app.routes``
    # holds 10 ``_IncludedRouter`` placeholders and 0 entries with a path.  A
    # negative assertion over that set can never fail: it would still pass if
    # ``/scalar`` were mounted behind a router.  ``_effective_routes`` follows
    # ``original_router`` recursively, and the count guard proves the scan saw
    # the mounted surface before concluding ``/scalar`` is absent from it.
    reachable = _effective_routes(app.routes)
    _assert_the_scan_matched_something(reachable, minimum=_MINIMUM_MOUNTED_OPERATIONS)
    assert "/scalar" not in {path for path, _ in reachable}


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
    # Same resolved scan as the negative case above, for the same reason and
    # with the same anti-vacuity guard, so the two assertions are held to one
    # oracle rather than to two differently-blind ones.
    reachable = _effective_routes(app.routes)
    _assert_the_scan_matched_something(reachable, minimum=_MINIMUM_MOUNTED_OPERATIONS)
    assert "/scalar" in {path for path, _ in reachable}
    assert app.swagger_ui_parameters["filter"] is True
    assert app.swagger_ui_parameters["docExpansion"] == "none"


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
                resources=(_Resource("raven_llm"), _Resource("raven_leases")),
                preserve_error=None,
            )
        )

    # The local-anonymous chat's LLM/lease pair went with that chat.
    assert calls == [
        "service_auth",
        "stream_store",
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
    monkeypatch.delenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", raising=False)
    monkeypatch.setattr(main, "initialize_raven_chat_service", lambda _app: (_Resource("raven_llm", fails=True), _Resource("raven_leases")))

    async def run() -> None:
        async with main._lifespan(FastAPI()):
            raise ValueError("body failed")

    with pytest.raises(ValueError, match="body failed"):
        asyncio.run(run())
    # A failing close is attempted and recorded, every later resource is still
    # closed, and the body's own error is the one that propagates.
    assert calls == ["service_auth", "raven_llm", "raven_leases"]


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


def _openapi_fixture_app(*, library: bool = False) -> FastAPI:
    app = FastAPI(title="fixture", version="1")
    router = APIRouter()

    @router.get("/v1/health/chat/live", tags=["chat-health"], operation_id="raven_chat_liveness")
    async def health():
        return {"status": "ok"}

    @router.post("/v1/raven/jobs", tags=["chat-jobs"], operation_id="raven_accept_chat_job")
    async def accept():
        return {"status": "accepted"}

    @router.post("/v1/raven/jobs/status", tags=["chat-jobs"], operation_id="raven_get_job_status")
    async def status():
        return {"status": "accepted"}

    @router.post("/v1/raven/jobs/cancel-uncertain", tags=["chat-jobs"], operation_id="raven_cancel_uncertain_job")
    async def cancel():
        return {"status": "cancelled"}

    @router.get(
        "/v1/chats/{chat_id}",
        tags=["chats"],
        operation_id="get_chat_header",
        openapi_extra={"security": [{"RavenServiceSignature": []}, {"LocalAnonymousCookie": []}]},
    )
    async def header(chat_id: str):
        return {"id": chat_id}

    @router.get("/v1/chats/{chat_id}/messages", tags=["chat-messages"], operation_id="list_chat_messages")
    async def history(chat_id: str):
        return {"messages": []}

    @router.get("/v1/chats/{chat_id}/memory/facts", tags=["chat-memory"], operation_id="list_chat_memory_facts")
    async def facts(chat_id: str):
        return {"facts": []}

    @router.post("/v1/chats/{chat_id}/messages/{message_id}/feedback", tags=["chat-feedback"], operation_id="set_chat_message_feedback")
    async def feedback(chat_id: str, message_id: str):
        return {"status": "saved"}

    @router.post("/v1/chats/{chat_id}/events", tags=["chat-activity"], operation_id="record_chat_event")
    async def activity(chat_id: str):
        return {"status": "saved"}

    # The administrator authority the fixture exercises.  It was the
    # analytics report until that route was removed in M8.2 (2026-10-12).
    @router.post("/v1/admin/identity-retirements", tags=["admin-identity"], operation_id="apply_identity_retirement")
    async def identity_retirement():
        return {"status": "ok"}

    if library:
        @router.post("/v1/data/documents", tags=["data"], operation_id="submit_document")
        async def library_document():
            return {"status": "pending"}

        @router.get("/v1/processes/{job_id}", tags=["processes"], operation_id="get_process")
        async def library_process(job_id: str):
            return {"job_id": job_id}

        @router.post("/v1/admin/academic-resources", tags=["admin-academic-resources"], operation_id="submit_academic_resource")
        async def library_public_resource():
            return {"status": "pending"}

    app.include_router(router)
    app.state.rag_library_runtime = object() if library else None
    return app


def test_native_openapi_presents_verified_raven_flow_and_no_local_projection() -> None:
    app = _openapi_fixture_app()
    _install_openapi_metadata(app)
    schema = app.openapi()

    assert list(schema["paths"]) == [
        "/v1/health/chat/live",
        "/v1/raven/jobs",
        "/v1/raven/jobs/status",
        "/v1/raven/jobs/cancel-uncertain",
        "/v1/chats/{chat_id}",
        "/v1/chats/{chat_id}/messages",
        "/v1/chats/{chat_id}/memory/facts",
        "/v1/chats/{chat_id}/messages/{message_id}/feedback",
        "/v1/chats/{chat_id}/events",
        "/v1/admin/identity-retirements",
    ]
    assert "/v1/local/session" not in schema["paths"]
    assert "/v1/chats" not in schema["paths"]
    assert "/v1/analytics/summary" not in schema["paths"]
    # Presentation follows the manual acceptance walk-through, so retrieval
    # reads before the question that depends on it.
    assert [tag["name"] for tag in schema["tags"]] == [
        "chat-health", "chat-jobs", "chats", "chat-messages", "chat-memory", "chat-feedback", "chat-activity", "admin-identity"
    ]
    assert "LocalAnonymousCookie" not in schema["components"]["securitySchemes"]
    assert "RavenServiceSignature" not in schema["components"]["securitySchemes"]
    assert schema["paths"]["/v1/raven/jobs"]["post"]["security"] == [{"RavenJobsSignature": []}]
    assert schema["paths"]["/v1/chats/{chat_id}"]["get"]["security"] == [{"RavenMetadataSignature": []}]
    assert schema["paths"]["/v1/admin/identity-retirements"]["post"]["security"] == [{"RavenAdminSignature": []}]
    assert "cannot mint" in schema["info"]["description"]
    assert "Swagger cannot mint" in schema["components"]["securitySchemes"]["RavenJobsSignature"]["description"]


def test_the_shipped_app_mounts_no_local_development_route_whatever_the_environment_says(monkeypatch) -> None:
    """The local-anonymous chat is retired, not merely hidden from the schema.

    The renderer used to hide its four operations while they stayed mounted.
    They are gone from the route table now -- checked on the resolved table,
    not a shallow walk -- and the flag that used to mount them makes the
    lifespan refuse to start instead of being silently ignored.
    """

    monkeypatch.setenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", "true")
    app = create_app()
    mounted = _effective_routes(app.routes)
    _assert_the_scan_matched_something(mounted, minimum=_MINIMUM_MOUNTED_OPERATIONS)
    assert not {
        ("/v1/local/session", "POST"),
        ("/v1/chats", "POST"),
        ("/v1/chats/{chat_id}/messages", "POST"),
        ("/v1/analytics/summary", "GET"),
    } & mounted
    assert ("/v1/chats/{chat_id}/messages", "GET") in mounted

    async def initialize_auth(app: FastAPI) -> None:
        app.state.raven_service_auth_settings = SimpleNamespace(mode="development")

    async def close_auth(_app: FastAPI) -> None:
        return None

    monkeypatch.setattr(main, "configure_safe_namespace_logging", lambda *_names: None)
    monkeypatch.setattr(main.RavenStreamSettings, "from_environment", lambda: SimpleNamespace(enabled=False))
    monkeypatch.setattr(main, "initialize_service_auth", initialize_auth)
    monkeypatch.setattr(main, "close_service_auth", close_auth)
    monkeypatch.setattr(
        main, "initialize_raven_chat_service", lambda _app: pytest.fail("startup must refuse before composing chat")
    )

    async def run() -> None:
        async with main._lifespan(FastAPI()):
            pytest.fail("the lifespan must not start")

    # Refused in development auth mode too: the old guard refused it only
    # under signed auth, because the routes then still existed.
    with pytest.raises(RuntimeError, match="RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS"):
        asyncio.run(run())


@pytest.mark.parametrize(("raw", "requested"), [
    ("1", True), ("true", True), ("TRUE", True), (" true ", True),
    ("", False), ("0", False), ("false", False), ("yes", False),
])
def test_the_retired_local_flag_is_read_with_the_spellings_it_always_had(monkeypatch, raw, requested) -> None:
    """``1``/``true`` turned the local chat on, so exactly those are refused now.

    The case table is the one ``test_local_dev_chat.py`` pinned for the
    retired reader, carried over so the refusal matches what used to enable.
    """

    monkeypatch.setenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", raw)
    assert main._local_anonymous_requested() is requested


def test_native_library_openapi_uses_distinct_scoped_signatures_without_hiding_routes() -> None:
    app = _openapi_fixture_app(library=True)
    schema = _render_openapi_for_runtime(app)

    schemes = schema["components"]["securitySchemes"]
    assert schema["paths"]["/v1/data/documents"]["post"]["security"] == [{"RavenLibrarySignature": []}]
    assert schema["paths"]["/v1/processes/{job_id}"]["get"]["security"] == [{"RavenLibrarySignature": []}]
    assert schema["paths"]["/v1/admin/academic-resources"]["post"]["security"] == [{"RavenLibraryAdminSignature": []}]
    assert "RavenLibrarySignature" in schemes
    assert "RavenLibraryAdminSignature" in schemes
    assert "Moderator" in schemes["RavenLibraryAdminSignature"]["description"]
    for methods in schema["paths"].values():
        for operation in methods.values():
            if isinstance(operation, dict):
                for requirement in operation.get("security", []):
                    assert set(requirement).issubset(schemes)


def test_openapi_tag_groups_cover_only_visible_tags_in_walk_through_order() -> None:
    app = _openapi_fixture_app(library=True)
    schema = _render_openapi_for_runtime(app)

    assert schema["x-tagGroups"] == [
        {"name": "0 \u00b7 Readiness", "tags": ["chat-health"]},
        {"name": "1 \u00b7 Library ingestion", "tags": ["data", "admin-academic-resources", "processes"]},
        {"name": "3 \u00b7 Ask a question", "tags": ["chat-jobs"]},
        {"name": "4 \u00b7 Conversation readback", "tags": ["chats", "chat-messages"]},
        {"name": "5 \u00b7 Memory, feedback, activity", "tags": ["chat-memory", "chat-feedback", "chat-activity"]},
        {"name": "9 \u00b7 Identity retirement", "tags": ["admin-identity"]},
    ]
    # The sidebar extension never invents a tag the flat list does not show.
    visible = [tag["name"] for tag in schema["tags"]]
    grouped = [tag for group in schema["x-tagGroups"] for tag in group["tags"]]
    assert sorted(grouped) == sorted(visible)
    assert grouped == visible


def test_openapi_tag_groups_omit_a_group_whose_tags_are_all_hidden() -> None:
    native = _render_openapi_for_runtime(_openapi_fixture_app())

    native_groups = [group["name"] for group in native["x-tagGroups"]]
    # The library group is absent because no isolated library runtime mounted:
    # its group disappears instead of appearing empty.
    assert "1 \u00b7 Library ingestion" not in native_groups
    assert all(group["tags"] for group in native["x-tagGroups"])
    # Group 8 ("Local development only") went with the retired local chat,
    # group 2 ("Retrieval") with ``POST /v1/nlp/search`` (2026-10-11), and
    # group 6 ("Administrator authorities": analytics report, training
    # drafts) with their tables (M8.2, 2026-10-12); the other numbers are
    # unchanged, so the bridge's walk-through is too.  WS3 (2026-10-29) reuses
    # 6 for the mobile assistant, rendered only behind its flag.
    assert [name for name, _tags in main._OPENAPI_TAG_GROUPS] == [
        "0 \u00b7 Readiness", "1 \u00b7 Library ingestion", "3 \u00b7 Ask a question",
        "4 \u00b7 Conversation readback", "5 \u00b7 Memory, feedback, activity",
        "6 \u00b7 Mobile assistant", "7 \u00b7 API health", "9 \u00b7 Identity retirement",
    ]
    assert "6 \u00b7 Mobile assistant" not in native_groups
    assert not {"chat-session", "chat-analytics", "admin-analytics", "admin-training"} & {
        tag["name"] for tag in main.OPENAPI_TAGS
    }


def test_openapi_tag_descriptions_carry_their_walk_through_step_prefix() -> None:
    schema = _render_openapi_for_runtime(_openapi_fixture_app(library=True))

    steps = {tag["name"]: main._TAG_TEST_STEP[tag["name"]] for tag in schema["tags"]}
    for tag in schema["tags"]:
        assert tag["description"].startswith(f"[{steps[tag['name']]}] ")
    # The step label is additive: the runtime-specific native wording still
    # follows it rather than being replaced.
    health = next(tag for tag in schema["tags"] if tag["name"] == "chat-health")
    assert health["description"].endswith("native-schema readiness before bridge work.")


def test_openapi_presentation_order_changes_no_path_set_and_no_security_block() -> None:
    for kwargs in ({}, {"library": True}):
        app = _openapi_fixture_app(**kwargs)
        raw = get_openapi(title=app.title, version=app.version, routes=app.routes)
        rendered = _render_openapi_for_runtime(_openapi_fixture_app(**kwargs))

        # The presentation hides nothing: with the local projection retired
        # there is no visibility rule left, so the path sets are equal.
        assert set(rendered["paths"]) == set(raw["paths"])
        for path, methods in rendered["paths"].items():
            assert set(methods) == set(raw["paths"][path])

        # Re-render into a deliberately different presentation order and prove
        # every operation keeps the same security requirement.  Reordering is
        # presentation only: it does not relax, add, or move an authority.
        shuffled = _render_openapi_for_runtime(_openapi_fixture_app(**kwargs))
        shuffled["paths"] = dict(sorted(shuffled["paths"].items(), reverse=True))
        assert list(shuffled["paths"]) != list(rendered["paths"])

        def requirements(schema: dict) -> dict:
            return {
                path: {method: operation.get("security") for method, operation in methods.items()}
                for path, methods in schema["paths"].items()
            }

        assert requirements(shuffled) == requirements(rendered)
        # A requirement is never invented for an operation that declared none
        # unless the runtime mapping above assigned a signed scheme.
        schemes = rendered["components"]["securitySchemes"]
        for methods in rendered["paths"].values():
            for operation in methods.values():
                for requirement in operation.get("security", []):
                    assert set(requirement).issubset(schemes)


def test_native_openapi_security_requirements_match_an_explicit_expected_map() -> None:
    schema = _render_openapi_for_runtime(_openapi_fixture_app(library=True))

    # Pinned so a future presentation change cannot quietly move an authority.
    #
    # One entry changed when the documentation-truthfulness fix landed, from
    # ``None`` (no block at all) to ``[]`` (an explicit, empty requirement
    # list).  Under a schema that declares no global ``security``, an absent
    # block and an empty list mean the same thing -- no credential required --
    # so this states what was previously only implied and relaxes nothing:
    #   /v1/health/chat/live  : None -> []
    # It is correct because the signed middleware's ``_route_policy`` does not
    # match that path, so no credential is in fact required there.  The
    # fixture's ``/v1/nlp/generate`` entry left with the route itself, which
    # was removed from the application (it always answered 503), and its
    # ``/v1/nlp/search`` entry with that route on 2026-10-11.  Every other
    # entry is byte-identical to before the fix.
    assert {
        path: {method: operation.get("security") for method, operation in methods.items()}
        for path, methods in schema["paths"].items()
    } == {
        "/v1/health/chat/live": {"get": []},
        "/v1/admin/academic-resources": {"post": [{"RavenLibraryAdminSignature": []}]},
        "/v1/data/documents": {"post": [{"RavenLibrarySignature": []}]},
        "/v1/processes/{job_id}": {"get": [{"RavenLibrarySignature": []}]},
        "/v1/raven/jobs": {"post": [{"RavenJobsSignature": []}]},
        "/v1/raven/jobs/status": {"post": [{"RavenJobsSignature": []}]},
        "/v1/raven/jobs/cancel-uncertain": {"post": [{"RavenJobsSignature": []}]},
        "/v1/chats/{chat_id}": {"get": [{"RavenMetadataSignature": []}]},
        "/v1/chats/{chat_id}/messages": {"get": [{"RavenMetadataSignature": []}]},
        "/v1/chats/{chat_id}/memory/facts": {"get": [{"RavenMetadataSignature": []}]},
        "/v1/chats/{chat_id}/messages/{message_id}/feedback": {"post": [{"RavenMetadataSignature": []}]},
        "/v1/chats/{chat_id}/events": {"post": [{"RavenMetadataSignature": []}]},
        "/v1/admin/identity-retirements": {"post": [{"RavenAdminSignature": []}]},
    }


def _concrete_path(path: str) -> str:
    """Substitute every template parameter so the middleware can classify it."""

    return _re.sub(r"\{[^}]+\}", "placeholder", path)


# The scheme a documented operation must name for each purpose the signed
# middleware applies to its path.  ``None`` means the middleware does not
# intercept the path at all, which an operation states as an empty list.
_PURPOSE_SCHEME = {
    ServicePurpose.JOBS: [{"RavenJobsSignature": []}],
    ServicePurpose.CHAT_METADATA: [{"RavenMetadataSignature": []}],
    ServicePurpose.ADMIN: [{"RavenAdminSignature": []}],
    ServicePurpose.LIBRARY: [{"RavenLibrarySignature": []}],
    ServicePurpose.LIBRARY_ADMIN: [{"RavenLibraryAdminSignature": []}],
    None: [],
}


def _middleware_requirement(path: str) -> list[dict[str, list[str]]]:
    """Ask the enforcement surface itself what a bridge caller needs here.

    A signature header is presented because that is what a documented bridge
    caller sends; the canonical chat-metadata routes are classified on exactly
    that signal.
    """

    policy = _route_policy({"path": _concrete_path(path), "headers": [(b"authorization", b"Signature x")]})
    return _PURPOSE_SCHEME[None if policy is None else policy.purpose]


# Every operation the signed middleware enforces that the native schema used
# to leave without any ``security`` block while the isolated library runtime
# was unmounted.  22 operations: a tester was told no credential was needed,
# and the middleware then answered 401.  17 since 2026-10-11, when five of
# them (``/v1/data/web``, ``/v1/data/my-files/{file_id}/download`` and
# ``/reindex``, ``/v1/nlp/search``, ``/v1/processes/{job_id}/retry``) were
# removed with no caller.
_PREVIOUSLY_UNDOCUMENTED_NON_LIBRARY_OPERATIONS = {
    ("/v1/admin/academic-resources", "get"),
    ("/v1/admin/academic-resources", "post"),
    ("/v1/admin/academic-resources/chapters", "post"),
    ("/v1/admin/academic-resources/nodes/{node_id}", "delete"),
    ("/v1/admin/academic-resources/nodes/{node_id}", "patch"),
    ("/v1/admin/academic-resources/tree", "get"),
    ("/v1/admin/academic-resources/web", "post"),
    ("/v1/admin/academic-resources/{resource_id}", "delete"),
    ("/v1/admin/academic-resources/{resource_id}/publication", "patch"),
    ("/v1/admin/academic-resources/{resource_id}/reindex", "post"),
    ("/v1/admin/academic-resources/{resource_id}/versions", "get"),
    ("/v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview", "get"),
    ("/v1/data/documents", "post"),
    ("/v1/data/library/tree", "get"),
    ("/v1/data/my-files", "get"),
    ("/v1/data/my-files/{file_id}", "delete"),
    ("/v1/processes/{job_id}", "get"),
}


def _native_app_schema(*, library: bool) -> dict:
    """Render the real application's schema, not a fixture's."""

    app = create_app()
    app.state.rag_library_runtime = object() if library else None
    return _render_openapi_for_runtime(app)


@pytest.mark.parametrize("library", [False, True])
def test_the_rendered_terminal_outcome_enum_is_the_answer_outcome_literal(library: bool) -> None:
    """M5.3 added ``outside_sources``; the published enum is the Literal, by set equality."""
    from typing import get_args

    from scr.DB.validation import AnswerOutcome

    schema = _native_app_schema(library=library)
    components = schema["components"]["schemas"]
    # Anti-vacuity: the component must be found, or the equality below says nothing.
    assert "RavenTerminalAnswerMetadata" in components
    outcome = components["RavenTerminalAnswerMetadata"]["properties"]["outcome"]
    assert set(outcome["enum"]) == set(get_args(AnswerOutcome))
    assert "outside_sources" in outcome["enum"]


@pytest.mark.parametrize("library", [False, True])
def test_native_openapi_leaves_no_operation_without_a_security_block(library: bool) -> None:
    """Every documented operation states its requirement, truthfully.

    The oracle is the enforcement surface itself: ``_route_policy``.  An
    operation the middleware intercepts must name that purpose's scheme, and an
    operation it does not intercept must say so with an empty list rather than
    by omitting the block.  Omission is what made 22 enforced operations read
    as "no credentials needed" while the middleware answered 401.
    """

    schema = _native_app_schema(library=library)
    schemes = schema["components"]["securitySchemes"]

    undeclared: list[tuple[str, str]] = []
    mismatched: list[tuple[str, str, object, object]] = []
    for path, methods in schema["paths"].items():
        expected = _middleware_requirement(path)
        for method, operation in methods.items():
            if not isinstance(operation, dict):
                continue
            if "security" not in operation:
                undeclared.append((path, method))
                continue
            if operation["security"] != expected:
                mismatched.append((path, method, operation["security"], expected))

    assert undeclared == []
    assert mismatched == []
    # Nothing documented references a scheme the schema does not define.
    for methods in schema["paths"].values():
        for operation in methods.values():
            for requirement in operation.get("security", []):
                assert set(requirement).issubset(schemes)


def test_native_non_library_openapi_documents_the_isolated_library_authorities() -> None:
    """Named, so the fix cannot silently revert to hiding these requirements."""

    schema = _native_app_schema(library=False)

    for path, method in sorted(_PREVIOUSLY_UNDOCUMENTED_NON_LIBRARY_OPERATIONS):
        operation = schema["paths"][path][method]
        assert operation["security"] == _middleware_requirement(path), (path, method)
        assert operation["security"] != []
    assert len(_PREVIOUSLY_UNDOCUMENTED_NON_LIBRARY_OPERATIONS) == 17


def test_the_library_runtime_changes_no_documented_security_requirement() -> None:
    """Mounting the library runtime may change what exists, never what is required."""

    without = _native_app_schema(library=False)
    with_runtime = _native_app_schema(library=True)

    def requirements(schema: dict) -> dict:
        return {
            (path, method): operation.get("security")
            for path, methods in schema["paths"].items()
            for method, operation in methods.items()
            if isinstance(operation, dict)
        }

    assert requirements(without) == requirements(with_runtime)


def test_documented_schemes_and_the_middleware_enforcement_surface_agree_route_by_route() -> None:
    """Pin the enforcement surface itself, so the oracle above cannot drift.

    This is the "nothing moved" half of the documentation fix.  It asserts the
    middleware's own classification for every path the real application
    publishes, including the four signed jobs readers that now authenticate
    before their body is parsed.
    """

    schema = _native_app_schema(library=False)
    purposes = {
        path: (None if policy is None else policy.purpose.value)
        for path in schema["paths"]
        for policy in (
            _route_policy({"path": _concrete_path(path), "headers": [(b"authorization", b"Signature x")]}),
        )
    }

    assert purposes == {
        "/v1/health/chat/live": None,
        "/v1/health/chat/ready": None,
        "/v1/health/live": None,
        "/v1/health/ready": None,
        "/v1/data/documents": "library",
        "/v1/data/library/tree": "library",
        "/v1/data/my-files": "library",
        "/v1/data/my-files/{file_id}": "library",
        "/v1/processes/{job_id}": "library",
        "/v1/admin/academic-resources": "library-admin",
        "/v1/admin/academic-resources/chapters": "library-admin",
        "/v1/admin/academic-resources/nodes/{node_id}": "library-admin",
        "/v1/admin/academic-resources/tree": "library-admin",
        "/v1/admin/academic-resources/web": "library-admin",
        "/v1/admin/academic-resources/{resource_id}": "library-admin",
        "/v1/admin/academic-resources/{resource_id}/publication": "library-admin",
        "/v1/admin/academic-resources/{resource_id}/reindex": "library-admin",
        "/v1/admin/academic-resources/{resource_id}/versions": "library-admin",
        "/v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview": "library-admin",
        # Added visibly: ``/v1/admin/identity-retirements`` was mounted into
        # the composition root while this map was pinned, and
        # ``_route_policy``'s generic ``/v1/admin/`` case classifies it with
        # the separate administrator purpose.  It is a new entry, not a
        # changed one -- every other entry in this map is byte-identical.
        "/v1/admin/identity-retirements": "admin",
        "/v1/admin/oauth-revocations": "admin",
        "/v1/admin/retirement-status": "admin",
        "/v1/admin/retirement-completions": "admin",
        "/v1/admin/raven-manifest": "admin",
        "/v1/admin/raven-removal-receipts": "admin",
        # Added visibly (M13 T13): the bridge's LMS change notice is routed to
        # the library-admin purpose *before* the ``/v1/admin/`` catch-all, so
        # it is the library keyring and not the separate administrator one.
        "/v1/admin/lms-sync/notify": "library-admin",
        "/v1/chats/{chat_id}": "chat-metadata",
        "/v1/chats/{chat_id}/events": "chat-metadata",
        # M13 T16: the LMS course button's selection, under the same chat
        # policy (``_route_policy``'s ``/v1/chats/`` case, owner and channel).
        "/v1/chats/{chat_id}/library-selection": "chat-metadata",
        "/v1/chats/{chat_id}/memory/facts": "chat-metadata",
        "/v1/chats/{chat_id}/memory/facts/{fact_id}": "chat-metadata",
        "/v1/chats/{chat_id}/messages": "chat-metadata",
        "/v1/chats/{chat_id}/messages/{message_id}/feedback": "chat-metadata",
        # All seven signed jobs routes, including the four reply/citation
        # readers added to the pre-parse set.
        "/v1/raven/jobs": "jobs",
        "/v1/raven/jobs/status": "jobs",
        "/v1/raven/jobs/cancel-uncertain": "jobs",
        "/v1/raven/jobs/citations": "jobs",
        "/v1/raven/jobs/citations/reply": "jobs",
        "/v1/raven/jobs/relevance/reply": "jobs",
        "/v1/raven/jobs/terminal/reply": "jobs",
    }


# Measured 2026-10-11 after the unused-code pass removed six operations with no
# caller (``POST /v1/data/web``, ``GET /v1/data/my-files/{file_id}/download``,
# ``POST /v1/data/my-files/{file_id}/reindex``, ``POST
# /v1/processes/{job_id}/retry``, ``POST /v1/nlp/search`` and ``PATCH
# /v1/chats/{chat_id}/memory/facts/{fact_id}``): ``create_app()`` mounts 43
# operations and renders the same 43 (49 on 2026-10-06, after the legacy
# persistence mode and the local-anonymous chat were retired; the local
# runtime's four operations used to be mounted whenever the ambient
# environment enabled them, which is where the earlier floor of 52 against 53
# came from).  M8.2 (2026-10-12) removed the six administrator analytics and
# training operations with their tables: measured 37 mounted and rendered.
# The floor is the measurement itself: an anti-vacuity guard, not a count
# assertion.
_MINIMUM_MOUNTED_OPERATIONS = 37


def _assert_the_scan_matched_something(operations, *, minimum: int) -> None:
    """Fail an empty or shallow scan instead of passing it.

    FastAPI 0.142 defers ``include_router``, so a freshly built app's
    ``app.routes`` holds ``_IncludedRouter`` placeholders whose ``.path`` is
    ``None``.  A shallow walk of ``app.routes`` therefore sees *nothing* an
    installer mounted -- measured on this application: 0 entries with a path,
    placeholders only, against 37 operations in the rendered schema (43 before
    M8.2 removed the analytics/training routes, 49 before
    the 2026-10-11 unused-code pass, 53 with the retired local-development
    routes, 54 before the dead ``/v1/nlp/generate`` route was removed).  A route
    assertion written that way passes by finding no routes at all.

    Every scan in this module is taken from the rendered schema rather than
    from ``app.routes``, which resolves the placeholders and sidesteps the
    problem.  This guard is the second defence: it asserts the scan actually
    matched operations, so if a future refactor reintroduces a shallow walk
    the proof fails loudly instead of becoming silently vacuous.
    """

    assert len(operations) >= minimum, (
        f"scan matched {len(operations)} operations, expected at least {minimum}; "
        "an empty or shallow scan makes every assertion below vacuous"
    )


def _policy_without_credentials(path: str):
    """What the middleware demands of a caller presenting nothing at all."""

    return _route_policy({"path": _concrete_path(path), "headers": []})


def _policy_with_a_signature(path: str):
    """What the middleware demands of a caller presenting a signature."""

    return _route_policy({"path": _concrete_path(path), "headers": [(b"authorization", b"Signature x")]})


# The seven signed jobs routes.  The middleware enforces every one with the
# JOBS purpose before the body is parsed.  (This set used to be derived from
# the retired legacy presentation's list of operations it left undeclared.)
_SIGNED_JOBS_OPERATIONS = {
    ("/v1/raven/jobs", "post"),
    ("/v1/raven/jobs/cancel-uncertain", "post"),
    ("/v1/raven/jobs/citations", "post"),
    ("/v1/raven/jobs/citations/reply", "post"),
    ("/v1/raven/jobs/relevance/reply", "post"),
    ("/v1/raven/jobs/status", "post"),
    ("/v1/raven/jobs/terminal/reply", "post"),
}


def _service_auth_holder() -> FastAPI:
    """A configured signed-mode holder for ``scope['app']``.

    One key per purpose, so a rejection can only be the route policy declining
    an unsigned caller, never a missing key.
    """

    holder = FastAPI()
    holder.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority=_AUTHORITY,
        keys=tuple(
            ServiceKey(key_id=f"key-{purpose.value}", purpose=purpose, site=_SITE, secret=b"s" * 32)
            for purpose in ServicePurpose
        ),
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )
    holder.state.raven_service_auth_replay_store = None
    holder.state.raven_chat_settings = SimpleNamespace(site=_SITE, service_token="x" * 32)
    return holder


_AUTHORITY = "rag-chat-api:8080"
_SITE = "raven.localhost"


class _RecordingDownstream:
    """Stand-in for FastAPI that records whether it was entered at all."""

    def __init__(self) -> None:
        self.entered: list[str] = []

    async def __call__(self, scope, receive, send) -> None:
        self.entered.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"{}"})


def _enforcement_decision(*, method: str, path: str, headers: dict[str, str]) -> tuple[int, bool]:
    """Drive the real signed middleware once and report (status, entered)."""

    status, entered, _received = _enforcement_decision_with_receive(method=method, path=path, headers=headers)
    return status, entered


def _enforcement_decision_with_receive(
    *, method: str, path: str, headers: dict[str, str]
) -> tuple[int, bool, int]:
    """Drive the real signed middleware once: (status, entered, receive() calls).

    Driven at the ASGI level with no ``httpx`` at all.  ``TestClient`` is an
    ``httpx.Client``, so a network guard cannot coexist with it, and only at
    this level can a test observe *whether the downstream application was
    entered*, which is the enforcement property itself: a rejection has to
    happen before FastAPI decodes anything.
    """

    downstream = _RecordingDownstream()
    holder = _service_auth_holder()
    middleware = main.SignedServiceAuthMiddleware(downstream, maximum_bytes=main.MAX_SIGNED_BODY_BYTES)

    raw = [(b"host", _AUTHORITY.encode("ascii")), (b"content-type", b"application/json")]
    raw += [(name.lower().encode("ascii"), value.encode("latin-1")) for name, value in headers.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": _concrete_path(path),
        "raw_path": _concrete_path(path).encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": raw,
        "client": ("127.0.0.1", 50000),
        "server": ("rag-chat-api", 8080),
        "app": holder,
    }
    messages: list[dict] = []
    calls = [0]

    async def receive() -> dict:
        calls[0] += 1
        if calls[0] > 1:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(middleware(scope, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    return start["status"], bool(downstream.entered), calls[0]


def test_the_openapi_presentation_changes_no_middleware_accept_or_reject_decision() -> None:
    """The documentation fix moves no authority.  This is the proof.

    The operation set is enumerated from the *raw* FastAPI schema, which
    ``_render_openapi_for_runtime`` never touches, so the presentation change
    cannot influence what is measured.  Each operation is then driven through
    the real ``SignedServiceAuthMiddleware`` twice -- once presenting nothing,
    once presenting a signature header -- and the accept/reject decision is
    checked against ``_route_policy``, the same oracle the schema is held to.

    A rejection must also prove the downstream was never entered: that is what
    "enforcement" means here, and it is unobservable through ``TestClient``.
    """

    app = create_app()
    raw = get_openapi(title=app.title, version=app.version, routes=app.routes)
    operations = sorted(
        (path, method.upper())
        for path, methods in raw["paths"].items()
        for method in methods
        if method.upper() not in {"HEAD", "OPTIONS"}
    )
    # The raw schema resolves the deferred routers; this proves it did.  Were
    # this a shallow ``app.routes`` walk it would yield nothing and every
    # accept/reject assertion below would be skipped silently.
    _assert_the_scan_matched_something(operations, minimum=_MINIMUM_MOUNTED_OPERATIONS)

    bare_rejected: set[tuple[str, str]] = set()
    signed_rejected: set[tuple[str, str]] = set()
    for path, method in operations:
        for label, headers in (("bare", {}), ("signed", {"authorization": "Signature bogus"})):
            status, entered = _enforcement_decision(method=method, path=path, headers=headers)
            policy = _policy_without_credentials(path) if label == "bare" else _policy_with_a_signature(path)
            if policy is None:
                # Not intercepted: the request reaches the application.
                assert (status, entered) == (200, True), (path, method, label)
            else:
                # Intercepted and unsigned: rejected before the app is entered.
                assert (status, entered) == (401, False), (path, method, label)
                (bare_rejected if label == "bare" else signed_rejected).add((path, method))

    # What is pinned is the shape, not a total.  Until 2026-10-06 the
    # canonical /v1/chats family was intercepted only once a signature (or a
    # routing header) was offered, so ``bare_rejected`` was a strict subset of
    # ``signed_rejected`` and the difference was exactly those 10 operations:
    # an unsigned request reached the application, which decoded its body
    # before the resolver answered 404.  The gate now intercepts that family
    # unconditionally, so which operations are enforced no longer depends on
    # what the caller presents.  The 33 enforced operations (39 before M8.2
    # removed the six analytics/training operations, 45 before the
    # 2026-10-11 unused-code pass removed six) are the full set less the 4
    # health probes; the floor is that measurement, an anti-vacuity guard, not
    # a count.
    assert len(bare_rejected) >= 33
    assert bare_rejected == signed_rejected
    assert {(path, method) for path, method in operations if path.startswith("/v1/chats")} <= bare_rejected
    # Every signed jobs route rejects an unsigned caller outright.
    for path, method in sorted(_SIGNED_JOBS_OPERATIONS):
        assert (path, method.upper()) in bare_rejected, (path, method)


# The only rendered operations the gate lets through without a credential.
# Every one is a body-less GET probe that takes no parameter at all, so there
# is nothing for FastAPI to decode on the way in.
_UNGATED_OPERATIONS = {
    ("/v1/health/chat/live", "GET"),
    ("/v1/health/chat/ready", "GET"),
    ("/v1/health/live", "GET"),
    ("/v1/health/ready", "GET"),
}


def test_no_rendered_operation_reaches_body_parsing_without_a_credential() -> None:
    """The sweep: every rendered operation, against what the gate intercepts.

    Driven per operation through the real middleware with no credential and a
    ``receive`` that counts its calls.  An operation is "gated" only if it is
    refused 401 with the app never entered *and* ``receive`` never awaited;
    the complement must be exactly the four health probes, by set equality.
    """

    app = create_app()
    schema = app.openapi()
    operations = sorted(
        (path, method.upper())
        for path, methods in schema["paths"].items()
        for method in methods
        if method.upper() not in {"HEAD", "OPTIONS"}
    )
    _assert_the_scan_matched_something(operations, minimum=_MINIMUM_MOUNTED_OPERATIONS)

    ungated: set[tuple[str, str]] = set()
    for path, method in operations:
        for headers in ({}, {"cookie": "raven_local_chat_session=valid"}):
            status, entered, received = _enforcement_decision_with_receive(method=method, path=path, headers=headers)
            if (status, entered, received) == (401, False, 0):
                continue
            assert (status, entered) == (200, True), (path, method, headers, status, entered, received)
            ungated.add((path, method))

    assert ungated == _UNGATED_OPERATIONS
    for path, method in sorted(_UNGATED_OPERATIONS):
        operation = schema["paths"][path][method.lower()]
        assert "requestBody" not in operation, (path, method)
        assert not operation.get("parameters"), (path, method)
    # And the documentation agrees: everything else names a credential.
    for path, method in operations:
        security = schema["paths"][path][method.lower()].get("security")
        if (path, method) in _UNGATED_OPERATIONS:
            assert not security or security == [{}] or security == [], (path, method, security)
        else:
            assert security and {} not in security, (path, method, security)


def test_the_sweep_detects_a_reopened_chats_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check of the sweep: restore the old header-conditional rule."""

    import scr.integrations.service_auth as service_auth

    real = service_auth._route_policy

    def conditional(scope):
        # The pre-fix rule: /v1/chats* only when a routing signal was present.
        path = scope.get("path", "")
        signals = (b"authorization", b"signature", b"signature-input", b"x-chat-owner", b"x-raven-channel")
        if path.startswith("/v1/chats") and not any(key.lower() in signals for key, _ in scope.get("headers", ())):
            return None
        return real(scope)

    monkeypatch.setattr(service_auth, "_route_policy", conditional)
    status, entered, received = _enforcement_decision_with_receive(
        method="PATCH", path="/v1/chats/{chat_id}", headers={}
    )
    assert (status, entered) == (200, True)
    with pytest.raises(AssertionError):
        test_no_rendered_operation_reaches_body_parsing_without_a_credential()


# --------------------------------------------------------------------------
# The identity-retirement endpoint is mounted by the composition root
# --------------------------------------------------------------------------
#
# The endpoint, its confirmation gate and its audit record are tested against
# a bare app in ``test/scr/stores/access/test_identity_retirement.py``.  What
# those tests cannot prove is the thing that was actually missing: that the
# shipped app mounts it.  Until it did, the route existed, was tested, and was
# reachable from nothing.

_RETIREMENT_ADMIN_KEY_SECRET = b"a" * 32


class _AcceptingReplayStore:
    """A nonce store that accepts every first use; no Redis, no socket."""

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _effective_routes(routes) -> set[tuple[str | None, str]]:
    """Flatten FastAPI's deferred ``include_router`` wrappers.

    ``app.routes`` holds ``_IncludedRouter`` placeholders for every included
    router, so a shallow scan of ``path`` sees nothing an installer mounted.
    """

    found: set[tuple[str | None, str]] = set()
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            found |= _effective_routes(included.routes)
            continue
        for method in getattr(route, "methods", None) or ():
            found.add((getattr(route, "path", None), method))
    return found


def _asgi_post(app, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """Drive one request through the composed middleware stack, at ASGI level.

    Deliberately not a ``TestClient``: a ``TestClient`` *is* an
    ``httpx.Client``, and the question here is whether the composed app routes
    and authenticates the request at all.  No lifespan is entered and nothing
    is started, so no dependency is contacted; ``pytest.ini`` also runs with
    ``--disable-socket``.
    """

    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"rag-chat-api:8080")]
        + [(name.encode("ascii"), value.encode("ascii")) for name, value in headers.items()],
        "server": ("rag-chat-api", 8080),
        "client": ("10.0.0.2", 51234),
    }
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    payload = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return status, payload


def _admin_signed_app(app, *, session_factory):
    """Put the app into the signed ADMIN posture a finished startup leaves."""

    from scr.shared.service_auth import ServiceAuthSettings, ServiceKey

    key = ServiceKey(
        key_id="admin-a",
        purpose=ServicePurpose.ADMIN,
        site="raven.localhost",
        secret=_RETIREMENT_ADMIN_KEY_SECRET,
    )
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="s" * 48)
    app.state.raven_chat_session_factory = session_factory
    app.state.raven_analytics_admin_settings = None
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _AcceptingReplayStore()
    return key


def _admin_signature(key, *, path: str, body: bytes) -> dict[str, str]:
    from datetime import UTC, datetime

    from scr.shared.service_auth import ServiceAuthRequest, sign_http_request

    return sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path=path,
            query="",
            headers={},
            body=body,
        ),
        key=key,
        owner_user_id=None,
        channel_id=None,
        nonce="n" * 24,
        created=datetime.now(UTC),
    )


def test_the_composition_root_mounts_the_identity_retirement_route() -> None:
    """A freshly built app already carries the route, before any startup.

    Building the app is the whole exercise.  The assertion holds before the
    lifespan has run, which is what makes it a statement about the composition
    root and not about a route added once the process had begun serving.
    """

    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    assert (IDENTITY_RETIREMENT_PATH, "POST") in _effective_routes(create_app().routes)
    # It lands on the already-existing ADMIN purpose policy, so it is signed
    # by the keyring that is already deployed and changes no auth file.
    policy = _route_policy({"path": IDENTITY_RETIREMENT_PATH, "headers": []})
    assert policy is not None
    assert policy.purpose is ServicePurpose.ADMIN


def test_the_mounted_identity_retirement_route_refuses_a_caller_without_an_admin_signature() -> None:
    """Reachable, and reachable only with a valid ADMIN signature."""

    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    app = create_app()

    def _forbidden_session_factory():  # pragma: no cover - must never run
        raise AssertionError("an unsigned caller reached the database")

    _admin_signed_app(app, session_factory=_forbidden_session_factory)
    body = (
        b'{"user_id": "retired-subject@example.invalid",'
        b' "confirmation_reference": "ticket-2026-0049", "state": "retired"}'
    )

    status, payload = _asgi_post(
        app, IDENTITY_RETIREMENT_PATH, body, {"content-type": "application/json"}
    )

    # Refused, and refused on the signature: a 404 would mean the route was
    # never mounted and a 503 would mean auth was never configured.
    assert status == 401
    assert status not in {404, 503}
    assert b"retired-subject" not in payload


def test_a_signed_legacy_retirement_request_is_refused_in_the_main_app(monkeypatch) -> None:
    """The real ADMIN middleware reaches the refusal without invoking purge."""

    from contextlib import nullcontext

    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    monkeypatch.setattr(
        "scr.stores.access.identity_retirement.purge_retired_identity",
        lambda _session, _user_id: pytest.fail("legacy route must never purge"),
    )
    app = create_app()
    key = _admin_signed_app(
        app,
        session_factory=lambda: nullcontext(type("_S", (), {"commit": lambda self: None})()),
    )
    body = (
        b'{"user_id": "retired-subject@example.invalid",'
        b' "confirmation_reference": "ticket-2026-0049", "state": "retired"}'
    )

    status, payload = _asgi_post(
        app,
        IDENTITY_RETIREMENT_PATH,
        body,
        {
            "content-type": "application/json",
            **_admin_signature(key, path=IDENTITY_RETIREMENT_PATH, body=body),
        },
    )

    assert status == 410
    assert b"retirement_endpoint_disabled" in payload
    assert b"retired-subject" not in payload


# --------------------------------------------------------------------------
# /v1/health/ready: what the deployed runtime needs, and never a model
# --------------------------------------------------------------------------


class _Untouchable:
    """A model client the readiness probe must never reach.

    Any attribute read fails the test, so a probe that so much as looks up a
    ``generate``/``embed``/``validate_configuration`` on it is caught -- not
    only one that completes a call.
    """

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)

    def __getattr__(self, attribute: str):
        raise AssertionError(f"the readiness probe touched {self._name}.{attribute}")


class _RecordingStore:
    def __init__(self, calls: list[str], *, fail: str | None = None) -> None:
        self._calls, self._fail = calls, fail

    def ping(self) -> None:
        self._calls.append("db.ping")
        if self._fail == "ping":
            raise RuntimeError("mysql://student:secret@db.internal/rag")

    def verify_schema(self) -> None:
        self._calls.append("db.verify_schema")
        if self._fail == "schema":
            raise RuntimeError("required chat table chats is missing")


class _RecordingLibraryReadiness:
    def __init__(self, calls: list[str], *, fail: bool = False) -> None:
        self._calls, self._fail = calls, fail

    def check_ready(self) -> None:
        self._calls.append("library.check_ready")
        if self._fail:
            raise RuntimeError("http://qdrant.internal:6333 refused")


def _ready_app(calls: list[str], *, library: bool = False, store_fail: str | None = None,
               library_fail: bool = False) -> FastAPI:
    app = FastAPI()
    state = app.state
    state.chat_store = _RecordingStore(calls, fail=store_fail)
    state.raven_chat_session_factory = object()
    state.raven_job_service = object()
    state.raven_metadata_service = object()
    for name in main._READINESS_NATIVE_WIRING:
        setattr(state, name, object())
    # Every paid or GPU-backed client the lifespan composes sits on app.state
    # beside what the probe reads.  None of them may be touched.
    state.chat_service = _Untouchable("chat_service")
    state.rag_library_runtime = object() if library else None
    state.rag_library_pipeline_readiness = _RecordingLibraryReadiness(calls, fail=library_fail) if library else None
    return app


@pytest.mark.parametrize(("library", "expected"), [
    (False, ["db.ping", "db.verify_schema"]),
    (True, ["db.ping", "db.verify_schema", "library.check_ready"]),
])
def test_readiness_checks_wiring_database_and_library_and_never_a_model(library, expected) -> None:
    calls: list[str] = []
    assert main._readiness_probe(_ready_app(calls, library=library)) is None
    assert calls == expected


def test_readiness_always_demands_the_native_wiring() -> None:
    """There is no non-native runtime left to excuse it.

    The probe used to skip the native lifecycle, read facade, history reader
    and training resolver unless ``raven_native_persistence_enabled`` was set
    on app state; that attribute no longer exists and nothing excuses them.
    """

    for name in main._READINESS_NATIVE_WIRING:
        calls: list[str] = []
        app = _ready_app(calls)
        setattr(app.state, name, None)
        with pytest.raises(main.ReadinessNotMet, match="^chat_wiring_missing$"):
            main._readiness_probe(app)
        assert calls == []


@pytest.mark.parametrize("slot", [*main._READINESS_CHAT_WIRING, *main._READINESS_NATIVE_WIRING])
def test_readiness_refuses_when_a_composed_dependency_is_missing(slot) -> None:
    calls: list[str] = []
    app = _ready_app(calls)
    setattr(app.state, slot, None)
    with pytest.raises(main.ReadinessNotMet, match="^chat_wiring_missing$"):
        main._readiness_probe(app)
    assert calls == [], "a missing dependency must be reported before any I/O"


@pytest.mark.parametrize("fail", ["ping", "schema"])
def test_readiness_reports_the_database_by_reason_code_only(fail) -> None:
    calls: list[str] = []
    with pytest.raises(main.ReadinessNotMet) as refusal:
        main._readiness_probe(_ready_app(calls, store_fail=fail))
    assert str(refusal.value) == "database_not_ready"
    assert "secret" not in str(refusal.value) and "chats" not in str(refusal.value)


def test_readiness_reports_an_unready_library_and_a_half_mounted_one() -> None:
    calls: list[str] = []
    with pytest.raises(main.ReadinessNotMet, match="^library_not_ready$"):
        main._readiness_probe(_ready_app(calls, library=True, library_fail=True))
    app = _ready_app([], library=True)
    app.state.rag_library_pipeline_readiness = None
    with pytest.raises(main.ReadinessNotMet, match="^library_wiring_missing$"):
        main._readiness_probe(app)


def test_the_readiness_route_answers_200_then_503_through_the_real_app(monkeypatch) -> None:
    """End to end through ``create_app``'s handlers: the probe the lifespan
    installs is what the route runs, and a failure is the constant envelope."""

    calls: list[str] = []
    app = create_app()
    ready = _ready_app(calls)
    for name in (*main._READINESS_CHAT_WIRING, *main._READINESS_NATIVE_WIRING,
                 "chat_service", "rag_library_runtime", "rag_library_pipeline_readiness"):
        setattr(app.state, name, getattr(ready.state, name))
    app.state.rag_readiness_probe = lambda: main._readiness_probe(app)
    client = TestClient(app)
    response = client.get("/v1/health/ready")
    assert (response.status_code, response.json()) == (200, {"status": "ready"})
    app.state.chat_store = _RecordingStore(calls, fail="ping")
    response = client.get("/v1/health/ready")
    assert response.status_code == 503
    assert response.json() == {"error": "dependency_unavailable", "detail": "RAG dependencies are not ready",
                               "request_id": response.headers["x-request-id"]}
    assert "secret" not in response.text and "db.internal" not in response.text


def test_the_lifespan_installs_the_readiness_probe_after_composition(monkeypatch) -> None:
    order: list[str] = []

    async def initialize_auth(app: FastAPI) -> None:
        app.state.raven_service_auth_settings = SimpleNamespace(mode="development")

    async def close_auth(_app: FastAPI) -> None:
        return None

    def compose_library(app: FastAPI):
        # The last composer before the probe now that the local-anonymous
        # chat (which used to run last) is retired.
        order.append(f"library:probe_installed={callable(getattr(app.state, 'rag_readiness_probe', None))}")
        return None

    monkeypatch.setattr(main, "configure_safe_namespace_logging", lambda *_names: None)
    monkeypatch.setattr(main.RavenStreamSettings, "from_environment", lambda: SimpleNamespace(enabled=False))
    monkeypatch.setattr(main, "initialize_service_auth", initialize_auth)
    monkeypatch.setattr(main, "close_service_auth", close_auth)
    monkeypatch.setattr(main, "initialize_raven_chat_service", lambda _app: None)
    monkeypatch.delenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", raising=False)
    monkeypatch.setattr(main, "initialize_isolated_library_runtime", compose_library)
    app = FastAPI()

    async def run() -> None:
        async with main._lifespan(app):
            order.append(f"serving:probe_installed={callable(getattr(app.state, 'rag_readiness_probe', None))}")
            with pytest.raises(main.ReadinessNotMet, match="^chat_wiring_missing$"):
                app.state.rag_readiness_probe()

    asyncio.run(run())
    assert order == ["library:probe_installed=False", "serving:probe_installed=True"]


# --- M13 (2026-10-13): the manual-upload fallback gate ----------------------


def test_the_manual_upload_gate_runs_inside_the_signed_gate() -> None:
    """Starlette's first ``user_middleware`` entry is the outermost wrapper.

    The gate must sit *inside* the signed gate (a request reaches it only
    after its signature was verified) and outside FastAPI's body decoding.
    """

    from scr.integrations.library_api import ManualUploadGateMiddleware
    from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware

    app = create_app()
    assert [entry.cls for entry in app.user_middleware] == [
        main.RequestObservabilityMiddleware,
        RetirementHttpBarrierMiddleware,
        # review-fix-a: a no-op unless CHAT_API_AUTH_MODE=frappe_bearer.
        main.ChatBearerGateMiddleware,
        main.SignedServiceAuthMiddleware,
        ManualUploadGateMiddleware,
    ]


def test_the_manual_upload_gate_closes_exactly_the_operations_that_stage_or_reindex_by_hand() -> None:
    """Set equality over the rendered schema: every staging route, nothing that reads or manages."""

    from scr.integrations.library_api import MANUAL_UPLOAD_OPERATIONS, is_manual_upload_request

    schema = _native_app_schema(library=True)
    operations = {
        (method.upper(), path)
        for path, item in schema["paths"].items()
        for method in item
        if method in {"get", "post", "put", "patch", "delete"}
    }
    _assert_the_scan_matched_something(operations, minimum=30)
    gated = {(method, path) for method, path in operations if is_manual_upload_request(method, _concrete_path(path))}
    assert gated == MANUAL_UPLOAD_OPERATIONS
    assert MANUAL_UPLOAD_OPERATIONS == {
        ("POST", "/v1/data/documents"),
        ("POST", "/v1/admin/academic-resources"),
        ("POST", "/v1/admin/academic-resources/web"),
        ("POST", "/v1/admin/academic-resources/{resource_id}/reindex"),
    }
    # The LMS change notice is how the sync is driven over HTTP; it is never gated.
    assert ("POST", "/v1/admin/lms-sync/notify") in operations - gated


def test_a_malformed_manual_upload_switch_refuses_api_startup(monkeypatch) -> None:
    """The lifespan parses the switch strictly; a typo must not silently open or close uploads."""

    from scr.shared.env_flags import library_manual_upload_enabled_from_environment

    monkeypatch.setenv("RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED", "off")
    with pytest.raises(RuntimeError, match="RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED must be true or false"):
        library_manual_upload_enabled_from_environment()
    assert main.library_manual_upload_enabled_from_environment is library_manual_upload_enabled_from_environment


# ---------------------------------------------------------------------------
# WS4: the retired bridge's surfaces are mounted only behind their flags
# ---------------------------------------------------------------------------

_WS4_LEGACY_BRIDGE_OPERATIONS = frozenset(
    {
        ("POST", "/v1/raven/jobs"),
        ("POST", "/v1/raven/jobs/status"),
        ("POST", "/v1/raven/jobs/citations"),
        ("POST", "/v1/raven/jobs/citations/reply"),
        ("POST", "/v1/raven/jobs/relevance/reply"),
        ("POST", "/v1/raven/jobs/terminal/reply"),
        ("POST", "/v1/raven/jobs/cancel-uncertain"),
        ("POST", "/v1/admin/lms-sync/notify"),
        ("POST", "/v1/admin/identity-retirements"),
    }
)


def _ws4_rendered_operations(app: FastAPI) -> set[tuple[str, str]]:
    operations = {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    _assert_the_scan_matched_something(operations, minimum=20)
    return operations


def test_ws4_the_surface_flags_default_to_off_and_parse_strictly(monkeypatch) -> None:
    for name in ("LEGACY_BRIDGE_ROUTES_ENABLED", "RAVEN_STREAM_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    assert main.ApiSurfaceSettings.from_environment() == main.ApiSurfaceSettings(
        legacy_bridge_routes_enabled=False, raven_stream_enabled=False
    )
    assert main.ApiSurfaceSettings.from_environment(
        {"LEGACY_BRIDGE_ROUTES_ENABLED": " TRUE ", "RAVEN_STREAM_ENABLED": ""}
    ) == main.ApiSurfaceSettings(legacy_bridge_routes_enabled=True, raven_stream_enabled=False)
    for name in ("LEGACY_BRIDGE_ROUTES_ENABLED", "RAVEN_STREAM_ENABLED"):
        with pytest.raises(RuntimeError, match=f"{name} must be true or false"):
            main.ApiSurfaceSettings.from_environment({name: "1"})


def test_ws4_the_legacy_bridge_operations_are_mounted_only_behind_their_flag(monkeypatch) -> None:
    monkeypatch.delenv("LEGACY_BRIDGE_ROUTES_ENABLED", raising=False)
    off = _ws4_rendered_operations(create_app())
    monkeypatch.setenv("LEGACY_BRIDGE_ROUTES_ENABLED", "true")
    on = _ws4_rendered_operations(create_app())
    # Exactly the bridge's nine operations move, and nothing else.
    assert on - off == _WS4_LEGACY_BRIDGE_OPERATIONS
    assert off <= on
    # The chat health probes are not bridge operations: always mounted.
    assert {("GET", "/v1/health/chat/live"), ("GET", "/v1/health/chat/ready")} <= off


def test_ws4_the_flag_changes_no_other_rendered_operation(monkeypatch) -> None:
    monkeypatch.delenv("LEGACY_BRIDGE_ROUTES_ENABLED", raising=False)
    off = create_app().openapi()["paths"]
    monkeypatch.setenv("LEGACY_BRIDGE_ROUTES_ENABLED", "true")
    on = create_app().openapi()["paths"]
    compared = 0
    for path, methods in off.items():
        for method, operation in methods.items():
            assert on[path][method] == operation, (method, path)
            compared += 1
    assert compared >= 20


def test_ws4_the_stream_websocket_is_mounted_only_behind_its_flag(monkeypatch) -> None:
    def paths(routes) -> set[str]:
        # ``_effective_routes`` keys on HTTP methods; a WebSocket route has none.
        found: set[str] = set()
        for route in routes:
            included = getattr(route, "original_router", None)
            if included is not None:
                found |= paths(included.routes)
            elif getattr(route, "path", None):
                found.add(route.path)
        return found

    def stream_mounted(app: FastAPI) -> bool:
        mounted = paths(app.routes)
        assert "/v1/health/chat/live" in mounted  # anti-vacuity: the scan sees routes
        return "/v1/raven/stream" in mounted

    monkeypatch.delenv("RAVEN_STREAM_ENABLED", raising=False)
    assert not stream_mounted(create_app())
    monkeypatch.setenv("RAVEN_STREAM_ENABLED", "true")
    assert stream_mounted(create_app())


def test_ws4_browser_auth_stays_off_by_default(monkeypatch) -> None:
    from scr.integrations.browser_auth.config import BrowserAuthSettings

    monkeypatch.delenv("RAVEN_BROWSER_AUTH_ENABLED", raising=False)
    assert BrowserAuthSettings.from_environment() is None
    assert create_app().state.browser_auth_settings is None


# ---------------------------------------------------------------------------
# WS3: the mobile assistant's three operations, behind their own flag
# ---------------------------------------------------------------------------

_WS3_MOBILE_OPERATIONS = frozenset(
    {
        ("POST", "/v1/assistant/ask"),
        ("GET", "/v1/assistant/turns/{request_id}"),
        ("GET", "/v1/assistant/turns"),
        ("GET", "/v1/assistant/status"),
        ("GET", "/v1/assistant/courses"),
        ("GET", "/v1/assistant/courses/{course}/lessons"),
        ("POST", "/v1/assistant/files"),
        ("GET", "/v1/assistant/files"),
        ("DELETE", "/v1/assistant/files/{file_id}"),
        ("GET", "/v1/assistant/conversations"),
    }
)


def test_ws3_the_mobile_flag_defaults_to_off_and_parses_strictly(monkeypatch) -> None:
    monkeypatch.delenv("ASSISTANT_MOBILE_API_ENABLED", raising=False)
    assert main.ApiSurfaceSettings.from_environment().assistant_mobile_api_enabled is False
    assert main.ApiSurfaceSettings.from_environment(
        {"ASSISTANT_MOBILE_API_ENABLED": "true"}
    ) == main.ApiSurfaceSettings(assistant_mobile_api_enabled=True)
    with pytest.raises(RuntimeError, match="ASSISTANT_MOBILE_API_ENABLED must be true or false"):
        main.ApiSurfaceSettings.from_environment({"ASSISTANT_MOBILE_API_ENABLED": "1"})


def test_ws3_off_the_mobile_routes_are_absent_from_the_openapi_and_on_exactly_they_are_added(monkeypatch) -> None:
    monkeypatch.delenv("ASSISTANT_MOBILE_API_ENABLED", raising=False)
    monkeypatch.delenv("LEGACY_BRIDGE_ROUTES_ENABLED", raising=False)
    off_schema = create_app().openapi()
    off = _ws4_rendered_operations_from(off_schema)
    assert not any(path.startswith("/v1/assistant") for _method, path in off)
    assert "AssistantMobileBearer" not in off_schema["components"]["securitySchemes"]
    assert "assistant-mobile" not in {tag["name"] for tag in off_schema["tags"]}
    monkeypatch.setenv("ASSISTANT_MOBILE_API_ENABLED", "true")
    on_schema = create_app().openapi()
    on = _ws4_rendered_operations_from(on_schema)
    assert on - off == _WS3_MOBILE_OPERATIONS and off <= on
    # Every operation that was there is byte-for-byte unchanged.
    for path, methods in off_schema["paths"].items():
        for method, operation in methods.items():
            assert on_schema["paths"][path][method] == operation, (method, path)
    for path in ("/v1/assistant/ask", "/v1/assistant/turns/{request_id}", "/v1/assistant/turns"):
        for operation in on_schema["paths"][path].values():
            assert operation["security"] == [{"AssistantMobileBearer": []}]
    assert on_schema["components"]["securitySchemes"]["AssistantMobileBearer"]["scheme"] == "bearer"


def _ws4_rendered_operations_from(schema: dict) -> set[tuple[str, str]]:
    operations = {
        (method.upper(), path)
        for path, methods in schema["paths"].items()
        for method in methods
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    _assert_the_scan_matched_something(operations, minimum=20)
    return operations


def test_ws3_the_signed_gate_does_not_intercept_the_mobile_routes() -> None:
    from scr.integrations.service_auth import service_route_policy

    for path in ("/v1/assistant/ask", "/v1/assistant/turns", "/v1/assistant/turns/x"):
        assert service_route_policy(path) is None


def test_every_mobile_assistant_operation_has_a_fixed_request_label() -> None:
    """Plan 2026-11-10 (phase 1): no ``/v1/assistant/*`` request is logged as ``POST_unknown``.

    The table is checked against the rendered schema (``app.openapi()``), both
    ways: each label names a mounted operation, and each mounted path has one.
    """

    from scr.integrations.assistant_mobile.composition import install_assistant_mobile_routes
    from scr.integrations.assistant_mobile.routes import ASSISTANT_ROUTE_LABELS

    app = FastAPI()
    install_assistant_mobile_routes(app)
    mounted = {path for path in app.openapi()["paths"] if path.startswith("/v1/assistant/")}
    assert mounted == set(ASSISTANT_ROUTE_LABELS)
    concrete = {
        "/v1/assistant/ask": "assistant_ask",
        "/v1/assistant/turns": "assistant_turns",
        "/v1/assistant/turns/6f1c1f43-7d0e-4c55-9d3e-1d2b3c4d5e6f": "assistant_turn",
        "/v1/assistant/conversations": "assistant_conversations",
        "/v1/assistant/status": "assistant_status",
        "/v1/assistant/courses": "assistant_courses",
        "/v1/assistant/courses/student-course/lessons": "assistant_course_lessons",
        "/v1/assistant/files": "assistant_files",
        "/v1/assistant/files/6f1c1f43-7d0e-4c55-9d3e-1d2b3c4d5e6f": "assistant_file",
    }
    assert set(concrete.values()) == set(ASSISTANT_ROUTE_LABELS.values())
    for path, label in concrete.items():
        assert _request_route_label(path) == label
    # An unlisted assistant path keeps a fixed label and never its raw segments.
    assert _request_route_label("/v1/assistant/student-secret/x") == "assistant_unknown"
    assert _request_route_label("/v1/assistant/courses/c/student-secret") == "assistant_unknown"


def test_retirement_completion_rejects_wrong_signed_purpose_before_sql():
    from scr.shared.service_auth import ServiceKey
    from scr.stores.access.retirement_completion_contract import COMPLETION_PATH
    app = create_app()
    def forbidden_factory():
        raise AssertionError('wrong-purpose request reached SQL')
    _admin_signed_app(app, session_factory=forbidden_factory)
    jobs = ServiceKey(key_id='jobs-a', purpose=ServicePurpose.JOBS, site='raven.localhost', secret=b'j' * 32)
    app.state.raven_service_auth_settings.keys = (jobs,)
    body = b'{}'
    status, _ = _asgi_post(app, COMPLETION_PATH, body, _admin_signature(jobs, path=COMPLETION_PATH, body=body))
    assert status == 401
