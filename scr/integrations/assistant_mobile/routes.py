"""HTTP surface and wiring of the mobile assistant API (WS3).

Three operations, mounted by ``scr/main.py`` only when
``ASSISTANT_MOBILE_API_ENABLED=true`` (``ApiSurfaceSettings``):

* ``POST /v1/assistant/ask``
* ``GET /v1/assistant/turns/{request_id}``
* ``GET /v1/assistant/turns?limit=&before=``

The signed service gate (``service_auth._route_policy``) does not intercept
``/v1/assistant/``: these routes authenticate the student's own OAuth bearer
token themselves, from the header alone, before a body byte is read.  Every
answer is the ``eye_college`` contract (``contract.py``): a ``message``
envelope on success, a Frappe-shaped body on error -- including an invalid
body (417, never FastAPI's 422).

``install_assistant_mobile_service`` runs in the lifespan, after the chat
runtime, the native lifecycle and the library runtime exist.  It installs the
service only in ``RAVEN_INTEGRATION_MODE=rest`` (the token check, the
enrolments and the dispatcher's mobile delivery all use the Frappe REST
integration) with the library runtime mounted; otherwise the routes answer
503 ``ServiceUnavailableError`` and one error line at startup says why.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import Any
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, MobileAuthDenied, bearer_token
from scr.integrations.assistant_mobile.channel import mobile_question_source
from scr.integrations.assistant_mobile.contract import AssistantAskRequest, frappe_error_body
from scr.integrations.assistant_mobile.service import (
    AssistantMobileService,
    MobileRefusal,
    MobileUnavailable,
)
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.errors import FrappeRestError
from scr.integrations.library_api import resolve_native_library_selection, resolve_saved_course_selection
from scr.integrations.raven_job_service import RavenJobQueueFull, RavenJobServiceError
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceError,
    VerifiedRavenSource,
)
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias

__all__ = [
    "ASSISTANT_MOBILE_SERVICE_STATE",
    "ASSISTANT_MOBILE_TAG",
    "FrappeEnrollmentReader",
    "LifecycleJobAcceptor",
    "RequestSelectionResolver",
    "build_assistant_mobile_service",
    "install_assistant_mobile_routes",
    "install_assistant_mobile_service",
]

LOGGER = logging.getLogger("rag.assistant.mobile")

ASSISTANT_MOBILE_SERVICE_STATE = "assistant_mobile_service"
ASSISTANT_MOBILE_TAG = "assistant-mobile"
_MAX_BODY_BYTES = 32 * 1024


# -- ports over the existing adapters -----------------------------------------


class FrappeEnrollmentReader:
    """``EnrollmentReader``: one live ``LMS Enrollment`` row read with the service account."""

    def __init__(self, client: FrappeRestClient) -> None:
        self._client = client

    def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
        try:
            return bool(self._client.list_enrollments(owner_user_id, course=course, limit=1))
        except FrappeRestError:
            raise MobileUnavailable("enrolment source unavailable") from None


class RequestSelectionResolver:
    """``SelectionResolver`` over the library's own selection validators.

    A whole course is resolved exactly like a course a Raven student chose
    (``resolve_saved_course_selection`` with the LMS course key); a lesson
    like a bridge-sent ``course_ref`` + ``lesson_refs`` selection
    (``resolve_native_library_selection``, the lesson's ``lms_node_alias``).
    """

    def __init__(self, request: Request) -> None:
        self._request = request

    async def resolve(self, *, owner_user_id: str, course: str, lesson: str | None) -> Any | None:
        try:
            course_ref = canonical_lms_course_ref(course)
            if lesson is None:
                return await resolve_saved_course_selection(
                    self._request, owner_user_id=owner_user_id, course_keys=(course_ref,)
                )
            return await resolve_native_library_selection(
                self._request, owner_user_id=owner_user_id, course_ref=course_ref,
                lesson_refs=(lms_node_alias("lesson", lesson),),
            )
        except HTTPException as error:
            if error.status_code == 403:
                raise MobileRefusal(403, "You are not enrolled in this course.") from None
            if error.status_code in {400, 404, 409, 422}:
                raise MobileRefusal(417, "This lesson is not available.") from None
            raise MobileUnavailable("library unavailable") from None
        except ValueError:
            raise MobileRefusal(417, "Invalid course or lesson.") from None


class LifecycleJobAcceptor:
    """``JobAcceptor``: the native acceptance use case and its queue limits."""

    def __init__(self, job_service: Any) -> None:
        self._job_service = job_service

    async def accept(self, source: VerifiedRavenSource, *, library_selection: Any) -> UUID:
        lifecycle = RavenNativeJobLifecycle(source_adapter=None, job_service=self._job_service)  # type: ignore[arg-type]
        try:
            accepted = await lifecycle.accept_verified_source(source, library_selection=library_selection)
        except RavenJobQueueFull:
            raise MobileUnavailable("job queue full") from None
        except (RavenJobServiceError, RavenNativeSourceError, ValueError):
            raise MobileRefusal(417, "The question could not be accepted.") from None
        return accepted.job_id


# -- composition ----------------------------------------------------------------


def build_assistant_mobile_service(
    app: FastAPI, *, settings: AssistantMobileSettings | None = None
) -> AssistantMobileService | None:
    """The service over this started app's runtime, or ``None`` (and why, logged)."""

    settings = settings if settings is not None else AssistantMobileSettings.from_environment()
    integration = raven_integration_for(app)
    chat_settings = getattr(app.state, "raven_chat_settings", None)
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    job_service = getattr(app.state, "raven_job_service", None)
    if integration.mode != "rest":
        LOGGER.error("assistant_mobile_unavailable reason=requires_rest_integration RAVEN_INTEGRATION_MODE=rest")
        return None
    if chat_settings is None or session_factory is None or job_service is None:
        LOGGER.error("assistant_mobile_unavailable reason=native_chat_runtime_missing")
        return None
    if getattr(app.state, "rag_library_runtime", None) is None:
        LOGGER.error("assistant_mobile_unavailable reason=library_runtime_missing")
        return None
    client = integration.rest_client()
    adapter = RavenNativeSourceAdapter(site=chat_settings.site, resolver=None)  # type: ignore[arg-type]
    return AssistantMobileService(
        settings=settings,
        verifier=BearerIdentityVerifier(client, cache_seconds=settings.token_cache_seconds),
        enrollments=FrappeEnrollmentReader(client),
        store=MobileTurnStore(session_factory),
        acceptor=LifecycleJobAcceptor(job_service),
        source_factory=partial(mobile_question_source, adapter=adapter),
        site=chat_settings.site,
    )


def install_assistant_mobile_service(app: FastAPI) -> None:
    """Lifespan step: put the service (or ``None``) on ``app.state``."""

    setattr(app.state, ASSISTANT_MOBILE_SERVICE_STATE, build_assistant_mobile_service(app))


# -- routes ---------------------------------------------------------------------


def _error(status_code: int, message: str) -> JSONResponse:
    headers = {"Retry-After": "1"} if status_code == 503 else None
    return JSONResponse(status_code=status_code, content=frappe_error_body(status_code, message), headers=headers)


async def _authenticated(request: Request) -> tuple[AssistantMobileService, str] | JSONResponse:
    """The header-only gate: token present, service mounted, token valid -- before any body byte."""

    try:
        token = bearer_token(request.headers.get("authorization"))
    except MobileAuthDenied:
        return _error(401, "Not permitted")
    service = getattr(request.app.state, ASSISTANT_MOBILE_SERVICE_STATE, None)
    if not isinstance(service, AssistantMobileService):
        return _error(503, "The assistant is not available.")
    try:
        return service, await service.identify(token)
    except MobileRefusal as refusal:
        return _error(refusal.status_code, refusal.message)
    except MobileUnavailable:
        return _error(503, "The assistant is not available.")


async def _run(call: Any) -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content=await call)
    except MobileRefusal as refusal:
        return _error(refusal.status_code, refusal.message)
    except MobileUnavailable:
        return _error(503, "The assistant is not available.")


_ERROR_SCHEMA = {
    "type": "object",
    "required": ["exc_type", "_server_messages"],
    "properties": {"exc_type": {"type": "string"}, "_server_messages": {"type": "string"}},
}
_ERRORS = {
    status: {"description": description, "content": {"application/json": {"schema": _ERROR_SCHEMA}}}
    for status, description in (
        (401, "AuthenticationError: no bearer token, or the site refused it."),
        (403, "PermissionError: not enrolled in the course."),
        (404, "DoesNotExistError: no such turn for this student."),
        (417, "ValidationError: invalid body or parameter (never 422)."),
        (429, "TooManyRequestsError: too many new questions in the window."),
        (503, "ServiceUnavailableError: retry after the Retry-After seconds."),
    )
}
_ENVELOPE = {
    "description": "The eye_college envelope: {\"message\": {\"data\": {...}, \"meta\": {\"server_time\": ...}}}.",
    "content": {"application/json": {"schema": {"type": "object", "required": ["message"]}}},
}

router = APIRouter(tags=[ASSISTANT_MOBILE_TAG])


@router.post(
    "/v1/assistant/ask",
    operation_id="assistant_mobile_ask",
    summary="Ask the course assistant (eye_college contract)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 403, 417, 429, 503)}},
    openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
        "schema": AssistantAskRequest.model_json_schema()}}}},
)
async def assistant_ask(request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > _MAX_BODY_BYTES):
        return _error(417, "Invalid request.")
    body = await request.body()
    if len(body) > _MAX_BODY_BYTES:
        return _error(417, "Invalid request.")
    return await _run(service.ask(owner, body, selections=RequestSelectionResolver(request)))


@router.get(
    "/v1/assistant/turns/{request_id}",
    operation_id="assistant_mobile_get_turn",
    summary="Read one of my turns by request_id",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 404, 503)}},
)
async def assistant_turn(request_id: str, request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(service.turn(owner, request_id))


@router.get(
    "/v1/assistant/turns",
    operation_id="assistant_mobile_list_turns",
    summary="List my turns, newest first (cursor: before / next_before)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 417, 503)}},
)
async def assistant_turns(request: Request, limit: str | None = None, before: str | None = None) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(service.turns(owner, limit=limit, before=before))


def install_assistant_mobile_routes(app: FastAPI) -> None:
    app.include_router(router)
