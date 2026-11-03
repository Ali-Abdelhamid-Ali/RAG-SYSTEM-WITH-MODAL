"""HTTP surface of the mobile assistant API (WS3; ``answering`` since review-fix-a).

Four operations, mounted by ``scr/main.py`` (``composition.
install_assistant_mobile_routes``) only when ``ASSISTANT_MOBILE_API_ENABLED=true``
(``ApiSurfaceSettings``):

* ``POST /v1/assistant/ask``
* ``GET /v1/assistant/turns/{request_id}``
* ``GET /v1/assistant/turns?course=&limit=&before=``
* ``GET /v1/assistant/status``

The signed service gate (``service_auth._route_policy``) does not intercept
``/v1/assistant/``: these routes authenticate the student's own OAuth bearer
token themselves, from the header alone, before a body byte is read.  Every
answer is the ``eye_college`` contract (``contract.py``): a ``message``
envelope on success, a Frappe-shaped body on error -- including an invalid
body (417, never FastAPI's 422).

The handlers know only the use case (``service.py``) on ``app.state``; the
adapters it runs over are wired by ``composition.py``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from scr.integrations.assistant_mobile.contract import AssistantAskRequest, frappe_error_body
from scr.integrations.assistant_mobile.service import (
    AssistantMobileService,
    MobileRefusal,
    MobileUnavailable,
)
from scr.shared.bearer_token import BearerTokenMalformed, bearer_token
from scr.shared.client_ip import client_ip

__all__ = [
    "ASSISTANT_MOBILE_SERVICE_STATE",
    "ASSISTANT_MOBILE_TAG",
    "router",
]

ASSISTANT_MOBILE_SERVICE_STATE = "assistant_mobile_service"
ASSISTANT_MOBILE_TAG = "assistant-mobile"
_MAX_BODY_BYTES = 32 * 1024


# -- routes ---------------------------------------------------------------------


def _error(status_code: int, message: str) -> JSONResponse:
    headers = {"Retry-After": "1"} if status_code == 503 else {"Retry-After": "60"} if status_code == 429 else None
    return JSONResponse(status_code=status_code, content=frappe_error_body(status_code, message), headers=headers)


async def _authenticated(request: Request) -> tuple[AssistantMobileService, str] | JSONResponse:
    """The header-only gate: token present, service mounted, token valid -- before any body byte.

    The client address (the failed-check budget's key) is the trusted header
    ``ASSISTANT_MOBILE_CLIENT_IP_HEADER`` when set, else the socket peer.
    """

    try:
        token = bearer_token(request.headers.get("authorization"))
    except BearerTokenMalformed:
        return _error(401, "Not permitted")
    service = getattr(request.app.state, ASSISTANT_MOBILE_SERVICE_STATE, None)
    if not isinstance(service, AssistantMobileService):
        return _error(503, "The assistant is not available.")
    address = client_ip(
        service.settings.client_ip_header, request.headers.get, request.client.host if request.client else None
    )
    try:
        principal = await service.identify(token, client_ip=address)
    except MobileRefusal as refusal:
        return _error(refusal.status_code, refusal.message)
    except MobileUnavailable:
        return _error(503, "The assistant is not available.")
    return service, principal.sub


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
        (429, "TooManyRequestsError: too many new questions in the window, or too many failed token checks."),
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
    return await _run(service.ask(owner, body, selections=service.selections(request)))


@router.get(
    "/v1/assistant/turns/{request_id}",
    operation_id="assistant_mobile_get_turn",
    summary="Read one of my turns by request_id",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 404, 429, 503)}},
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
    summary="List my turns, newest first, optionally of one course (cursor: before / next_before)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 417, 429, 503)}},
)
async def assistant_turns(
    request: Request, limit: str | None = None, before: str | None = None, course: str | None = None
) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(service.turns(owner, limit=limit, before=before, course=course))


@router.get(
    "/v1/assistant/status",
    operation_id="assistant_mobile_status",
    summary="Whether the app shows the assistant screen (data.assistant_grounded)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 429, 503)}},
)
async def assistant_status(request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, _owner = gate
    return JSONResponse(status_code=200, content=service.status())
