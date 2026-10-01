"""Mountable FastAPI application factory for the RAG module."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from uuid import uuid4

from dotenv import load_dotenv

# Settings modules read environment values during import, so this must happen
# before importing controllers, graph code, or Modal/Qdrant adapters.
load_dotenv()

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from scr.controllers.basecontroller import DomainError
from scr.controllers.datacontroller import DataController
from scr.controllers.nlpcontroller import NLPController
from scr.controllers.processcontroller import ProcessController
from scr.controllers.projectcontroller import ProjectController
from scr.integrations.raven_chat_service import (
    initialize_raven_chat_service,
    install_raven_chat_routes,
)
from scr.integrations.chat_api import install_chat_api_routes
from scr.integrations.chat_memory_api import install_chat_memory_routes
from scr.integrations.chat_metadata_api import install_chat_metadata_routes
from scr.integrations.local_dev_chat import (
    COOKIE_NAME,
    initialize_local_dev_chat,
    install_local_dev_chat,
    local_anonymous_enabled,
)
from scr.integrations.local_analytics_service import install_local_analytics_routes
from scr.integrations.raven_analytics_service import install_raven_analytics_routes
from scr.integrations.streaming import RavenStreamPublisher, RavenStreamSettings, RedisRavenStreamEventStore
from scr.integrations.streaming.websocket_api import install_raven_stream_routes
from scr.integrations.service_auth import (
    SignedServiceAuthMiddleware,
    close_service_auth,
    documentation_urls,
    initialize_service_auth,
)
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES
from scr.routes import register_rag_routes
from scr.stores.llm.medmo_modal_client import get_medmo_client
from scr.stores.vectordb.provision import check_provisioned_collections
from scr.observability import (
    SafeStageTimer,
    configure_observability_identity,
    configure_safe_namespace_logging,
    start_observability_span,
    suppress_unsafe_transport_loggers,
)

logger = logging.getLogger("rag.api")
_HTTP_METHODS = frozenset({"GET", "POST", "PATCH", "DELETE"})


def _request_route_label(path: str) -> str:
    """Classify a request without ever retaining an untrusted URL segment.

    A route template is useful operationally; a raw path can contain student
    identifiers and must not be put in a log.  This intentionally returns a
    small fixed vocabulary, including ``unknown`` for every unlisted route.
    """

    exact = {
        "/v1/raven/jobs": "raven_jobs",
        "/v1/raven/jobs/status": "raven_job_status",
        "/v1/raven/jobs/cancel-uncertain": "raven_job_cancel",
        "/v1/raven/stream": "raven_stream",
        "/v1/health/chat/live": "chat_live",
        "/v1/health/chat/ready": "chat_ready",
        "/v1/local/session": "local_session",
        "/v1/chats": "chats_collection",
        "/v1/analytics/summary": "local_analytics",
        "/v1/admin/analytics/report": "admin_analytics",
        "/v1/admin/training/drafts": "admin_training_drafts",
        "/v1/admin/training/list": "admin_training_list",
        "/v1/admin/training/export": "admin_training_export",
    }
    if path in exact:
        return exact[path]
    if path.startswith("/v1/chats/"):
        if path.endswith("/memory/facts"):
            return "chat_memory_facts"
        if "/memory/facts/" in path:
            return "chat_memory_fact"
        if path.endswith("/events"):
            return "chat_events"
        if "/messages/" in path and path.endswith("/feedback"):
            return "chat_feedback"
        if path.endswith("/messages"):
            return "chat_messages"
        return "chat_header"
    if path.startswith("/v1/data/"):
        return "rag_data"
    if path.startswith("/v1/nlp/"):
        return "rag_nlp"
    if path.startswith("/v1/processes/"):
        return "rag_processes"
    if path.startswith("/v1/admin/academic-resources"):
        return "rag_academic_admin"
    if path.startswith("/v1/health/"):
        return "rag_health"
    return "unknown"

OPENAPI_TAGS = [
    {"name": "chat-session", "description": "Start the loopback local session before using a local cookie."},
    {"name": "chats", "description": "Create a chat, then read its header or set a manual title within the resolved owner scope."},
    {"name": "chat-messages", "description": "Send a local question or read an owner-scoped message page for a chat."},
    {"name": "chat-jobs", "description": "Accept, inspect, and safely acknowledge durable Raven chat work."},
    {"name": "chat-memory", "description": "Explicitly approve, list, or remove owner-scoped memory facts."},
    {"name": "chat-feedback", "description": "Set or clear owner-scoped feedback on an assistant message."},
    {"name": "chat-activity", "description": "Record one bounded, server-timestamped chat UI transition."},
    {"name": "chat-analytics", "description": "Read a bounded, content-free analytics summary for the local session."},
    {"name": "admin-analytics", "description": "Use the separate administration token for bounded aggregate reporting."},
    {"name": "admin-training", "description": "Curate, review, correct, list, and export approved training examples with separate authority."},
    {"name": "data", "description": "RAG data and private-file operations."},
    {"name": "admin-academic-resources", "description": "Academic resource administration."},
    {"name": "processes", "description": "RAG process status and retry."},
    {"name": "nlp", "description": "Trusted-context RAG generation."},
    {"name": "health", "description": "RAG application health."},
    {"name": "chat-health", "description": "Raven chat liveness and schema readiness."},
]

# This affects only the serialized documentation.  FastAPI routing still uses
# the registered route table and never reads this order.
OPENAPI_PATH_ORDER = (
    "/v1/local/session",
    "/v1/chats",
    "/v1/chats/{chat_id}",
    "/v1/chats/{chat_id}/messages",
    "/v1/raven/jobs",
    "/v1/raven/jobs/status",
    "/v1/raven/jobs/cancel-uncertain",
    "/v1/chats/{chat_id}/memory/facts",
    "/v1/chats/{chat_id}/memory/facts/{fact_id}",
    "/v1/chats/{chat_id}/messages/{message_id}/feedback",
    "/v1/chats/{chat_id}/events",
    "/v1/analytics/summary",
    "/v1/admin/analytics/report",
    "/v1/admin/training/drafts",
    "/v1/admin/training/list",
    "/v1/admin/training/{example_id}",
    "/v1/admin/training/{example_id}/review",
    "/v1/admin/training/export",
)


def _install_openapi_metadata(app: FastAPI) -> None:
    """Add documentation-only tag ordering and the existing local cookie contract."""

    def documented_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes, tags=OPENAPI_TAGS)
        order = {path: index for index, path in enumerate(OPENAPI_PATH_ORDER)}
        paths = schema.get("paths", {})
        # Stable sorting makes the training review flow readable without
        # changing route precedence or handler behavior.
        schema["paths"] = dict(
            item
            for _, item in sorted(
                enumerate(paths.items()),
                key=lambda entry: (order.get(entry[1][0], len(order)), entry[0]),
            )
        )
        components = schema.setdefault("components", {})
        schemes = components.setdefault("securitySchemes", {})
        schemes["LocalAnonymousCookie"] = {
            "type": "apiKey",
            "in": "cookie",
            "name": COOKIE_NAME,
            "description": "HttpOnly local-development session cookie. The runtime also enforces loopback host and Origin checks.",
        }
        schemes["RavenServiceSignature"] = {
            "type": "http",
            "scheme": "signature",
            "description": "RFC 9421 service signature with site-, purpose-, owner-, and channel-bound claims. Browser callers do not hold this credential.",
        }
        app.openapi_schema = schema
        return schema

    app.openapi = documented_openapi  # type: ignore[method-assign]


def _safe_request_id(value: str | None) -> str:
    """Create server-owned correlation identity; incoming values are ignored."""
    return str(uuid4())


class _NoopObservabilitySpan:
    """Fallback when optional telemetry construction itself is unavailable."""

    trace_id = uuid4().hex

    def mark_error(self, _error: BaseException) -> None:
        return None

    def end(self) -> None:
        return None


def _safe_span_mark_error(span: object, error: BaseException) -> None:
    try:
        span.mark_error(error)  # type: ignore[attr-defined]
    except Exception:
        return None


def _safe_span_end(span: object) -> None:
    try:
        span.end()  # type: ignore[attr-defined]
    except Exception:
        return None


class RequestObservabilityMiddleware:
    """Pure ASGI timing through final body, disconnect, or application error.

    No request or response body is read.  The middleware records only a fixed
    route label and opaque correlation id, and is therefore safe for streamed
    medical responses as well as regular JSON routes.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The API owns correlation identifiers.  A browser/client header is
        # never accepted as a cross-request correlation capability.
        request_id = _safe_request_id(None)
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope.get("method") if scope.get("method") in _HTTP_METHODS else "unknown"
        route_label = _request_route_label(scope.get("path", ""))
        source_id = f"{method}_{route_label}"
        try:
            span = start_observability_span("http_request", request_id=request_id)
        except Exception:
            span = _NoopObservabilitySpan()
        trace_id = span.trace_id
        timer = SafeStageTimer.begin("http_request", trace_id=trace_id, request_id=request_id, source_id=source_id)
        response_status: int | None = None
        response_completed = False
        disconnected = False
        terminal_recorded = False

        def finish_response() -> None:
            nonlocal terminal_recorded
            if terminal_recorded:
                return
            terminal_recorded = True
            outcome = "success" if isinstance(response_status, int) and response_status < 400 else "failure"
            timer.end(source_id=source_id, http_status=response_status, outcome=outcome)
            if outcome == "failure":
                _safe_span_mark_error(span, RuntimeError("http_response_error"))

        async def receive_wrapped():
            nonlocal disconnected
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
            return message

        async def send_wrapped(message) -> None:
            nonlocal response_status, response_completed
            if message.get("type") == "http.response.start":
                raw_headers = list(message.get("headers", ()))
                raw_headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": raw_headers}
                response_status = message.get("status")
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                response_completed = True
                # This is the measured boundary: bytes were successfully
                # handed to ASGI transport.  Background tasks are excluded.
                finish_response()

        try:
            await self.app(scope, receive_wrapped, send_wrapped)
        except asyncio.CancelledError:
            if not terminal_recorded:
                timer.end(outcome="cancelled", source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, asyncio.CancelledError())
            raise
        except Exception as error:
            if not terminal_recorded:
                timer.fail(error, source_id=source_id, http_status=response_status)
            _safe_span_mark_error(span, error)
            raise
        else:
            if response_completed:
                # A disconnect after final delivery cannot retroactively turn
                # an already-sent response into a cancelled request.
                pass
            elif disconnected:
                timer.end(outcome="cancelled", source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, asyncio.CancelledError())
            else:
                error = RuntimeError("incomplete_asgi_response")
                timer.fail(error, source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, error)
        finally:
            _safe_span_end(span)


def _readiness_probe(app: FastAPI) -> None:
    missing = [
        name
        for name in ("rag_file_catalog", "rag_resource_catalog", "rag_job_queue")
        if getattr(app.state, name, None) is None
    ]
    if missing:
        logger.error("rag_readiness_failed reason=missing_parent_dependencies dependencies=%s", ",".join(missing))
        raise RuntimeError(f"Parent FastAPI app has not installed: {', '.join(missing)}")
    get_medmo_client().validate_configuration()
    # This checks Qdrant collections, vector dimensions/distance, and payload
    # indexes. It intentionally does not load a Modal model or run inference.
    try:
        check_provisioned_collections()
    except Exception as error:
        logger.error("rag_readiness_failed reason=qdrant_not_ready error_type=%s", type(error).__name__)
        raise


@asynccontextmanager
async def _lifespan(app: FastAPI):
    configure_observability_identity(
        service_name="rag-chat-api",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("rag", "raven")
    suppress_unsafe_transport_loggers()
    # Analytics-backed RAG telemetry is installed only after the Raven DB
    # factory exists; this does not run inference or create a second session.
    stream_store = None
    resources = None
    local_resources = None
    body_error: BaseException | None = None
    try:
        stream_settings = RavenStreamSettings.from_environment()
        stream_store = RedisRavenStreamEventStore(stream_settings) if stream_settings.enabled else None
        if stream_store is not None:
            await stream_store.ping()
        app.state.raven_stream_settings = stream_settings
        app.state.raven_stream_store = stream_store
        app.state.raven_stream_publisher = RavenStreamPublisher(stream_store) if stream_store is not None else None
        await initialize_service_auth(app)
        if (
            getattr(app.state.raven_service_auth_settings, "mode", None) == "signed"
            and local_anonymous_enabled()
        ):
            raise RuntimeError("local anonymous chat is forbidden while signed service auth is enabled")
        resources = initialize_raven_chat_service(app)
        initialize_rag_services(app)
        local_resources = initialize_local_dev_chat(app)
        yield
    except BaseException as error:
        # Keep application shutdown/cancellation semantics intact.  Cleanup
        # failures are logged below but must never replace this original error.
        body_error = error
        raise
    finally:
        await _close_lifespan_resources(
            app,
            stream_store=stream_store,
            local_resources=local_resources,
            resources=resources,
            preserve_error=body_error,
        )


async def _close_lifespan_resources(
    app: FastAPI,
    *,
    stream_store: object | None,
    local_resources: tuple[object, object] | None,
    resources: tuple[object, object] | None,
    preserve_error: BaseException | None,
) -> None:
    """Attempt every owned shutdown step without hiding an earlier failure."""

    closers: list[tuple[str, object]] = [("service_auth", lambda: close_service_auth(app))]
    if stream_store is not None:
        closers.append(("stream_store", stream_store.close))
    for prefix, group in (("local", local_resources), ("raven", resources)):
        if group is not None:
            llm, leases = group
            closers.extend(((f"{prefix}_llm", llm.close), (f"{prefix}_leases", leases.close)))

    first_error: BaseException | None = None
    for name, close in closers:
        try:
            await close()
        except BaseException as error:
            # A shutdown path can include cancellation.  Record it, still give
            # the remaining independently owned clients a chance to close, and
            # re-raise it after cleanup when there was no earlier body failure.
            logger.error("rag_shutdown_close_failed resource=%s error_type=%s", name, type(error).__name__)
            if first_error is None:
                first_error = error
    if first_error is not None and preserve_error is None:
        raise first_error


def initialize_rag_services(app: FastAPI) -> None:
    """Initialize lazy RAG controllers for a host app's own lifespan."""
    # These are application-scoped, lazily initialized clients. No models are
    # loaded here, and host-provided catalog/queue ports are never overwritten.
    data_controller = getattr(app.state, "rag_data_controller", None)
    if not isinstance(data_controller, DataController):
        data_controller = DataController()
        app.state.rag_data_controller = data_controller
    if not isinstance(getattr(app.state, "rag_project_controller", None), ProjectController):
        app.state.rag_project_controller = ProjectController(data_controller=data_controller)
    if not isinstance(getattr(app.state, "rag_process_controller", None), ProcessController):
        app.state.rag_process_controller = ProcessController(data_controller=data_controller)
    if not isinstance(getattr(app.state, "rag_nlp_controller", None), NLPController):
        recorder = None
        session_factory = getattr(app.state, "raven_chat_session_factory", None)
        if session_factory is not None:
            from scr.helper import QDRANT_EXAMS_COLLECTION, QDRANT_MATERIALS_COLLECTION, QDRANT_PRIVATE_COLLECTION
            from scr.stores.Orchestration.retrieval_telemetry import SQLAlchemyRetrievalRecorder
            from scr.stores.llm.rag_telemetry import SQLAlchemyRagModelTelemetryAdapter

            # The controller adds this recorder only after it receives the
            # parent-verified access and ChatContext. The recorder independently
            # rechecks chat ownership before persisting selected Qdrant rows.
            recorder = SQLAlchemyRetrievalRecorder(
                session_factory,
                collection_by_group={
                    "private_uploads": QDRANT_PRIVATE_COLLECTION,
                    "course_materials": QDRANT_MATERIALS_COLLECTION,
                    "exams": QDRANT_EXAMS_COLLECTION,
                },
            )
        app.state.rag_nlp_controller = NLPController(
            retrieval_recorder=recorder,
            model_telemetry_adapter=(SQLAlchemyRagModelTelemetryAdapter(session_factory) if session_factory is not None else None),
        )
    app.state.rag_readiness_probe = lambda: _readiness_probe(app)


def configure_rag_services(
    app: FastAPI,
    *,
    file_catalog: object,
    resource_catalog: object,
    job_queue: object,
) -> None:
    """Install parent-owned persistence/queue adapters before app startup."""
    app.state.rag_file_catalog = file_catalog
    app.state.rag_resource_catalog = resource_catalog
    app.state.rag_job_queue = job_queue


def _error_payload(request: Request, *, error: str, detail: str) -> dict[str, str | None]:
    return {
        "error": error,
        "detail": detail,
        "request_id": getattr(request.state, "request_id", None),
    }


def _documentation_urls() -> dict[str, str | None]:
    """Compatibility wrapper for the shared FastAPI auth documentation policy."""

    return documentation_urls()


def create_app() -> FastAPI:
    """Create an app containing assembly/configuration only, never endpoints."""
    app = FastAPI(title="Student Assistant API", version="1.0.0", lifespan=_lifespan, **_documentation_urls())
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    app.add_middleware(RequestObservabilityMiddleware)

    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, error: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content=_error_payload(request, error=error.error_code, detail=error.message),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_payload(request, error="validation_error", detail="Invalid request"),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
        logger.error(
            "rag_unhandled_error request_id=%s type=%s",
            getattr(request.state, "request_id", None),
            type(error).__name__,
        )
        return JSONResponse(
            status_code=500,
            content=_error_payload(request, error="internal_error", detail="Unexpected server error"),
        )

    register_rag_routes(app)
    install_raven_chat_routes(app)
    install_raven_stream_routes(app)
    install_raven_analytics_routes(app)
    install_local_dev_chat(app)
    install_chat_api_routes(app)
    install_chat_metadata_routes(app)
    install_chat_memory_routes(app)
    install_local_analytics_routes(app)
    _install_openapi_metadata(app)
    return app


app = create_app()
