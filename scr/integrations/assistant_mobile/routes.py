"""HTTP surface of the mobile assistant API (WS3; ``answering`` since review-fix-a).

The operations below are mounted by ``scr/main.py`` (``composition.
install_assistant_mobile_routes``) only when ``ASSISTANT_MOBILE_API_ENABLED=true``
(``ApiSurfaceSettings``):

* ``POST /v1/assistant/ask``
* ``GET /v1/assistant/turns/{request_id}?wait=`` (``wait``: long-poll seconds)
* ``GET /v1/assistant/turns?course=&general=&conversation_id=&limit=&before=``
* ``GET /v1/assistant/conversations?course=`` (no ``course``: the general conversations)
* ``GET /v1/assistant/status``
* ``POST /v1/assistant/files``, ``GET /v1/assistant/files?course=``,
  ``DELETE /v1/assistant/files/{file_id}`` (a student's own course files, ``files.py``)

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

import json
import random
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from scr.shared.retirement_http_admission import acquire_http_identity, HttpIdentityUnavailable, retirement_http_enabled
from scr.integrations.assistant_mobile.contract import (
    MAX_SELECTED_FILES,
    MAX_SELECTED_LESSONS,
    AssistantAskRequest,
    frappe_error_body,
)
from scr.integrations.assistant_mobile.files import MobileFiles, UploadedFile
from scr.integrations.assistant_mobile.service import (
    AssistantMobileService,
    MobileRefusal,
    MobileUnavailable,
)
from scr.observability import log_metric
from scr.shared.bearer_token import BearerTokenMalformed, bearer_token
from scr.shared.client_ip import client_ip
from scr.shared.image_type import MAX_IMAGE_BYTES

__all__ = [
    "ASSISTANT_MOBILE_FILES_STATE",
    "ASSISTANT_MOBILE_SERVICE_STATE",
    "ASSISTANT_MOBILE_TAG",
    "ASSISTANT_ROUTE_LABELS",
    "assistant_route_label",
    "router",
]

ASSISTANT_MOBILE_SERVICE_STATE = "assistant_mobile_service"
ASSISTANT_MOBILE_FILES_STATE = "assistant_mobile_files"
#: Non-file form fields of an upload (``course``, ``request_id``) and their room.
_UPLOAD_FORM_FIELDS = 4
_UPLOAD_FORM_OVERHEAD_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 1024 * 1024
#: The text fields of a multipart ``ask`` (the same names as the JSON body).
_ASK_FIELDS = ("course", "question", "lesson", "mode", "request_id", "material", "conversation_id")
#: Repeatable form fields (one value per lesson or own file), 2026-11-04.
_ASK_LIST_FIELDS = ("lessons", "files")
ASSISTANT_MOBILE_TAG = "assistant-mobile"
_MAX_BODY_BYTES = 32 * 1024


# -- routes ---------------------------------------------------------------------


#: Every path of this API; the app's own handlers answer an unknown one in Frappe's shape too.
ASSISTANT_PATH_PREFIX = "/v1/assistant/"
_GENERIC_MESSAGES = {404: "Not found.", 405: "Method not allowed.", 500: "Unexpected server error."}
_GENERIC_REASONS = {404: "route_not_found", 405: "method_not_allowed", 500: "unexpected_error"}

#: The fixed label of every operation of this API (plan 2026-11-10, phase 1):
#: the request middleware (``scr/main.py``) and the ``mobile_refusal`` line
#: both name a request by it, never by its raw path (which holds ids).  The
#: key is the route template; the method is the middleware's own prefix.
ASSISTANT_ROUTE_LABELS = {
    "/v1/assistant/ask": "assistant_ask",
    "/v1/assistant/turns": "assistant_turns",
    "/v1/assistant/turns/{request_id}": "assistant_turn",
    "/v1/assistant/conversations": "assistant_conversations",
    "/v1/assistant/status": "assistant_status",
    "/v1/assistant/courses": "assistant_courses",
    "/v1/assistant/courses/{course}/lessons": "assistant_course_lessons",
    "/v1/assistant/files": "assistant_files",
    "/v1/assistant/files/{file_id}": "assistant_file",
}
_UNLISTED_ASSISTANT_ROUTE = "assistant_unknown"


def assistant_route_label(path: str) -> str | None:
    """The fixed label of a ``/v1/assistant/`` path, ``assistant_unknown`` for an unlisted one; else ``None``."""

    if not isinstance(path, str) or not path.startswith(ASSISTANT_PATH_PREFIX):
        return None
    parts = path[len(ASSISTANT_PATH_PREFIX):].split("/")
    template: str | None = None
    if len(parts) == 1 and parts[0]:
        template = ASSISTANT_PATH_PREFIX + parts[0]
    elif len(parts) == 2 and parts[0] == "turns" and parts[1]:
        template = "/v1/assistant/turns/{request_id}"
    elif len(parts) == 2 and parts[0] == "files" and parts[1]:
        template = "/v1/assistant/files/{file_id}"
    elif len(parts) == 3 and parts[0] == "courses" and parts[1] and parts[2] == "lessons":
        template = "/v1/assistant/courses/{course}/lessons"
    return ASSISTANT_ROUTE_LABELS.get(template or "", _UNLISTED_ASSISTANT_ROUTE)


def _path(request: Request) -> str:
    return request.scope.get("path", "") if isinstance(request.scope.get("path"), str) else ""


def _log_refusal(path: str, status_code: int, reason: str) -> None:
    """One ``mobile_refusal`` line: the route's label, the code reason and the status -- never text.

    The ambient request/trace ids join it to the request line; the student's
    words, the token and the e-mail never reach it.
    """

    log_metric(
        "mobile_refusal",
        route_label=assistant_route_label(path) or _UNLISTED_ASSISTANT_ROUTE,
        refusal_reason=reason,
        http_status=status_code,
    )


def assistant_error_response(path: str, status_code: int) -> JSONResponse | None:
    """Frappe's error shape for a 404/405/500 under ``/v1/assistant/`` (the app expects one shape); else ``None``."""

    if not path.startswith(ASSISTANT_PATH_PREFIX) or status_code not in _GENERIC_MESSAGES:
        return None
    return _error(path, status_code, _GENERIC_MESSAGES[status_code], reason=_GENERIC_REASONS[status_code])


def _retry_after(base_seconds: int, jitter_seconds: int) -> str:
    """``base`` plus a random 0..``jitter`` seconds (capacity review 2026-11-09).

    A fixed ``Retry-After`` sent to a refused burst brings every client back
    in the same second (thundering herd); spreading the retries over the
    jitter window is the "full jitter" remedy (AWS Architecture Blog,
    "Exponential Backoff and Jitter").
    """

    return str(base_seconds + (random.randint(0, jitter_seconds) if jitter_seconds > 0 else 0))


def _jitter(settings: Any) -> int:
    return int(getattr(settings, "retry_jitter_seconds", 0) or 0)


def _error(
    path: str, status_code: int, message: str, *, reason: str, settings: Any = None, retry_after: int = 1,
) -> JSONResponse:
    """The contract's error body; every refusal of this API leaves through here and logs one line."""

    _log_refusal(path, status_code, reason)
    headers = (
        {"Retry-After": _retry_after(retry_after, _jitter(settings))} if status_code == 503
        else {"Retry-After": _retry_after(60, _jitter(settings))} if status_code == 429
        else None
    )
    return JSONResponse(status_code=status_code, content=frappe_error_body(status_code, message), headers=headers)


def _refusal(path: str, refusal: MobileRefusal, settings: Any = None) -> JSONResponse:
    return _error(path, refusal.status_code, refusal.message, reason=refusal.reason, settings=settings)


def _unavailable(path: str, settings: Any, unavailable: MobileUnavailable) -> JSONResponse:
    return _error(
        path, 503, "The assistant is not available.", reason=unavailable.reason, settings=settings,
        retry_after=unavailable.retry_after_seconds,
    )


def _in_progress(content: Any) -> bool:
    data = content.get("message", {}).get("data") if isinstance(content, dict) else None
    return isinstance(data, dict) and data.get("status") == "request_in_progress"


async def _authenticated(request: Request, *, require_epoch: bool = False, private: bool = True) -> tuple[AssistantMobileService, Any] | JSONResponse:
    """The header-only gate: token present, service mounted, token valid -- before any body byte.

    The client address (the failed-check budget's key) is the trusted header
    ``ASSISTANT_MOBILE_CLIENT_IP_HEADER`` when set, else the socket peer.
    """

    path = _path(request)
    try:
        token = bearer_token(request.headers.get("authorization"))
    except BearerTokenMalformed:
        reason = "token_missing" if not request.headers.get("authorization") else "token_malformed"
        return _error(path, 401, "Not permitted", reason=reason)
    service = getattr(request.app.state, ASSISTANT_MOBILE_SERVICE_STATE, None)
    if not isinstance(service, AssistantMobileService):
        return _error(path, 503, "The assistant is not available.", reason="service_not_mounted")
    address = client_ip(
        service.settings.client_ip_header, request.headers.get, request.client.host if request.client else None,
        trusted_hops=service.settings.client_ip_trusted_hops,
    )
    try:
        protected = private and retirement_http_enabled(request.scope)
        principal = await service.identify(token, client_ip=address, require_epoch=True) if require_epoch or protected else await service.identify(token, client_ip=address)
        if private and not protected:
            return _error(path, 503, "The assistant is not available.", reason="identity_unavailable", settings=service.settings)
        if protected:
            try:
                await acquire_http_identity(request.scope, owner=principal.sub, epoch=principal.identity_epoch)
            except HttpIdentityUnavailable:
                return _error(path, 503, "The assistant is not available.", reason="identity_unavailable", settings=service.settings)
    except MobileRefusal as refusal:
        return _refusal(path, refusal, service.settings)
    except MobileUnavailable as unavailable:
        return _unavailable(path, service.settings, unavailable)
    return service, principal if require_epoch else principal.sub


async def _run(request: Request, call: Any, settings: Any = None) -> JSONResponse:
    """200 with the envelope; a turn still in progress says when to read it again (B2)."""

    try:
        content = await call
    except MobileRefusal as refusal:
        return _refusal(_path(request), refusal, settings)
    except MobileUnavailable as unavailable:
        return _unavailable(_path(request), settings, unavailable)
    headers = None
    if settings is not None and _in_progress(content):
        headers = {"Retry-After": _retry_after(int(settings.poll_after_seconds), _jitter(settings))}
    return JSONResponse(status_code=200, content=content, headers=headers)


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
    summary="Ask the course assistant (eye_college contract), optionally with up to 4 images",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 403, 417, 429, 503)}},
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/json": {"schema": AssistantAskRequest.model_json_schema()},
        "multipart/form-data": {"schema": {
            "type": "object", "required": ["request_id"],
            "properties": {
                **{name: {"type": "string"} for name in _ASK_FIELDS},
                "lessons": {"type": "array", "items": {"type": "string"},
                            "description": "LMS lesson names; repeat the field (material=selection)"},
                "files": {"type": "array", "items": {"type": "string", "format": "uuid"},
                          "description": "The student's own file_id values; repeat the field (material=selection)"},
                "image": {"type": "array", "maxItems": 4, "items": {"type": "string", "format": "binary"},
                          "description": "Up to 4 images (repeat the field), each a PNG, JPEG, WebP, BMP, TIFF, GIF or "
                                         "DICOM (.dcm) file of at most 25 MiB; the server resizes each to what the "
                                         "model reads and deletes them once answered."},
            },
        }},
    }}},
)
async def assistant_ask(request: Request) -> JSONResponse:
    multipart = (request.headers.get("content-type") or "").lower().startswith("multipart/form-data")
    gate = await _authenticated(request, require_epoch=True) if multipart else await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    if multipart:
        return await _ask_with_image(request, service, owner.sub, owner.identity_epoch)
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > _MAX_BODY_BYTES):
        return _error(_path(request), 417, "Invalid request.", reason="body_too_large", settings=service.settings)
    body = await request.body()
    if len(body) > _MAX_BODY_BYTES:
        return _error(_path(request), 417, "Invalid request.", reason="body_too_large", settings=service.settings)
    epoch = getattr(request.state, "retirement_identity_epoch", None)
    return await _run(request, service.ask(owner, body, selections=service.selections(request), identity_epoch=epoch), service.settings)


async def _ask_with_image(request: Request, service: AssistantMobileService, owner: str, identity_epoch: str) -> JSONResponse:
    """``ask`` as ``multipart/form-data``: the same fields plus up to ``max_images`` ``image`` parts (2026-11-03)."""

    image_limit = getattr(service.image_stager, "max_input_bytes", MAX_IMAGE_BYTES)
    max_images = service.settings.max_images
    declared = request.headers.get("content-length")
    # A chunked body (no Content-Length) is bounded by the proxy's
    # ``client_max_body_size``; it is spooled to ``TMPDIR`` while parsed.
    if declared is not None and (
        not declared.isdigit() or int(declared) > max_images * image_limit + _MAX_BODY_BYTES
    ):
        return _error(_path(request), 417, "Invalid request.", reason="body_too_large", settings=service.settings)
    try:
        form = await request.form(
            max_files=max_images, max_fields=len(_ASK_FIELDS) + MAX_SELECTED_LESSONS + MAX_SELECTED_FILES,
            max_part_size=_MAX_BODY_BYTES,
        )
    except Exception:  # noqa: BLE001 - any multipart refusal is the contract's 417
        return _error(_path(request), 417, "Invalid request.", reason="invalid_multipart", settings=service.settings)
    try:
        fields: dict[str, Any] = {
            name: form.get(name) for name in _ASK_FIELDS if isinstance(form.get(name), str) and form.get(name)
        }
        for name in _ASK_LIST_FIELDS:
            values = [value for value in form.getlist(name) if isinstance(value, str) and value]
            if values:
                fields[name] = values
        uploads = [item for item in form.getlist("image") if hasattr(item, "read")]
        images = tuple([await _read_file(upload, image_limit) for upload in uploads])
        body = json.dumps(fields, ensure_ascii=False).encode("utf-8")
        return await _run(
            request, service.ask(owner, body, selections=service.selections(request), images=images, identity_epoch=identity_epoch), service.settings,
        )
    except MobileRefusal as refusal:
        return _refusal(_path(request), refusal, service.settings)
    finally:
        await form.close()


@router.get(
    "/v1/assistant/turns/{request_id}",
    operation_id="assistant_mobile_get_turn",
    summary="Read one of my turns by request_id; ?wait=<seconds> holds it until the turn ends (long-poll)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 404, 429, 503)}},
)
async def assistant_turn(
    request_id: str, request: Request, conversation_id: str | None = None, wait: str | None = None,
) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(request, service.turn(owner, request_id, conversation_id=conversation_id, wait=wait), service.settings)


@router.get(
    "/v1/assistant/turns",
    operation_id="assistant_mobile_list_turns",
    summary="List my turns, newest first, optionally of one course, of the general (course-less) conversations "
            "(general=true) or of one conversation (cursor: before / next_before)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 417, 429, 503)}},
)
async def assistant_turns(
    request: Request, limit: str | None = None, before: str | None = None, course: str | None = None,
    conversation_id: str | None = None, general: str | None = None,
) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(request, service.turns(owner, limit=limit, before=before, course=course,
                                    conversation_id=conversation_id, general=general), service.settings)


@router.get(
    "/v1/assistant/conversations",
    operation_id="assistant_mobile_list_conversations",
    summary="List my conversations in one course (no course: my general conversations), newest activity first "
            "(cursor: before / next_before)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 417, 429, 503)}},
)
async def assistant_conversations(
    request: Request, course: str | None = None, limit: str | None = None, before: str | None = None,
) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(request, service.conversations(owner, course=course, limit=limit, before=before), service.settings)


@router.get(
    "/v1/assistant/status",
    operation_id="assistant_mobile_status",
    summary="Whether the app shows the assistant screen (data.assistant_grounded)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 429, 503)}},
)
async def assistant_status(request: Request) -> JSONResponse:
    gate = await _authenticated(request, private=False)
    if isinstance(gate, JSONResponse):
        return gate
    service, _owner = gate
    return JSONResponse(status_code=200, content=service.status())


@router.get(
    "/v1/assistant/courses",
    operation_id="assistant_mobile_courses",
    summary="The courses I may pick: course (the LMS Course name), title, chapter_count",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 429, 503)}},
)
async def assistant_courses(request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(request, service.courses(owner, request), service.settings)


@router.get(
    "/v1/assistant/courses/{course}/lessons",
    operation_id="assistant_mobile_course_lessons",
    summary="One course's chapters and lessons: the LMS names `lessons` in ask takes, titles, order",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 404, 417, 429, 503)}},
)
async def assistant_course_lessons(course: str, request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    service, owner = gate
    return await _run(request, service.lessons(owner, course, request), service.settings)


# -- student files (files.py) ------------------------------------------------------


def _files(request: Request) -> MobileFiles | JSONResponse:
    files = getattr(request.app.state, ASSISTANT_MOBILE_FILES_STATE, None)
    if not isinstance(files, MobileFiles):
        return _error(_path(request), 503, "The assistant is not available.", reason="files_not_mounted")
    return files


async def _read_file(upload: Any, limit: int) -> bytes:
    """One uploaded file, read in chunks and refused (417) past ``limit`` bytes or when empty."""

    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(_READ_CHUNK_BYTES):
        total += len(chunk)
        if total > limit:
            raise MobileRefusal(417, "A file is larger than the limit.", reason="file_too_large")
        chunks.append(chunk)
    if not chunks:
        raise MobileRefusal(417, "A file is empty.", reason="file_empty")
    return b"".join(chunks)


@router.post(
    "/v1/assistant/files",
    operation_id="assistant_mobile_upload_files",
    summary="Upload my files to a course (multipart: course, request_id, file...)",
    status_code=202,
    responses={202: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 403, 417, 429, 503)}},
)
async def assistant_upload_files(request: Request) -> JSONResponse:
    gate = await _authenticated(request, require_epoch=True)
    if isinstance(gate, JSONResponse):
        return gate
    _service, principal = gate
    request.state.mobile_upload_principal = principal
    owner = principal.sub
    files = _files(request)
    if isinstance(files, JSONResponse):
        return files
    settings = files.settings
    declared = request.headers.get("content-length")
    ceiling = settings.max_files_per_upload * settings.file_max_bytes + _UPLOAD_FORM_OVERHEAD_BYTES
    if declared is not None and (not declared.isdigit() or int(declared) > ceiling):
        return _error(_path(request), 417, "The upload is larger than the limit.", reason="upload_too_large",
                      settings=_service.settings)
    try:
        form = await request.form(max_files=settings.max_files_per_upload, max_fields=_UPLOAD_FORM_FIELDS)
    except Exception:  # noqa: BLE001 - any multipart refusal is the contract's 417
        return _error(_path(request), 417, "Invalid upload.", reason="invalid_multipart", settings=_service.settings)
    try:
        uploads = [item for item in form.getlist("file") if hasattr(item, "read")]
        gateway = files.gateway(request)
        course, request_id = await files.begin_upload(
            owner, course=form.get("course"), request_id=form.get("request_id"), count=len(uploads)
        )
        # Every file is read and checked before any is staged (plan 1.3): all or nothing.
        received = [
            UploadedFile(
                filename=getattr(upload, "filename", None), content_type=getattr(upload, "content_type", None),
                content=await _read_file(upload, settings.file_max_bytes),
            )
            for upload in uploads
        ]
        accepted = await files.upload(owner, gateway=gateway, course=course, request_id=request_id, files=received)
        return JSONResponse(status_code=202, content=files.uploaded(course=course, request_id=request_id, files=accepted))
    except MobileRefusal as refusal:
        return _refusal(_path(request), refusal, _service.settings)
    except MobileUnavailable as unavailable:
        return _unavailable(_path(request), _service.settings, unavailable)
    finally:
        await form.close()


@router.get(
    "/v1/assistant/files",
    operation_id="assistant_mobile_list_files",
    summary="List my files in a course, newest first, with their status (cursor: before / next_before)",
    responses={200: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 403, 417, 429, 503)}},
)
async def assistant_list_files(
    request: Request, course: str | None = None, limit: str | None = None, before: str | None = None
) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    _service, owner = gate
    files = _files(request)
    if isinstance(files, JSONResponse):
        return files
    try:
        gateway = files.gateway(request)
    except MobileUnavailable as unavailable:
        return _unavailable(_path(request), _service.settings, unavailable)
    return await _run(request, files.page(owner, gateway=gateway, course=course, limit=limit, before=before), _service.settings)


@router.delete(
    "/v1/assistant/files/{file_id}",
    operation_id="assistant_mobile_delete_file",
    summary="Delete one of my files",
    status_code=202,
    responses={202: _ENVELOPE, **{status: _ERRORS[status] for status in (401, 404, 429, 503)}},
)
async def assistant_delete_file(file_id: str, request: Request) -> JSONResponse:
    gate = await _authenticated(request)
    if isinstance(gate, JSONResponse):
        return gate
    _service, owner = gate
    files = _files(request)
    if isinstance(files, JSONResponse):
        return files
    try:
        gateway = files.gateway(request)
        return JSONResponse(status_code=202, content=await files.delete(owner, gateway=gateway, file_id=file_id))
    except MobileRefusal as refusal:
        return _refusal(_path(request), refusal, _service.settings)
    except MobileUnavailable as unavailable:
        return _unavailable(_path(request), _service.settings, unavailable)
