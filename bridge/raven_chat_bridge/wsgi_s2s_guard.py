"""Bound signed service-to-service request bodies before Frappe parses JSON.

Frappe builds ``form_dict`` before bridge whitelisted methods and hooks run.  This
WSGI wrapper is deliberately limited to the bridge-only POST methods that
are authenticated with RFC 9421; ordinary Raven routes and uploads pass through
unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from io import BytesIO
from typing import Any
from urllib.parse import parse_qsl

from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.wsgi import LimitedStream

MAX_S2S_BODY_BYTES = 98_304
S2S_METHODS = frozenset(
    {
        "raven_chat_bridge.events.deliver_job_result",
        "raven_chat_bridge.api.native_browser_context",
        "raven_chat_bridge.api.native_browser_submit_envelope",
        "raven_chat_bridge.api.native_browser_pending_handoffs",
        "raven_chat_bridge.api.acknowledge_browser_acceptance",
        "raven_chat_bridge.api.save_browser_library_selection",
        "raven_chat_bridge.api.native_browser_pdf_attachments",
        "raven_chat_bridge.api.read_browser_private_pdf",
        "raven_chat_bridge.api.native_browser_library_preference",
        "raven_chat_bridge.native_reader.resolve_native_source",
        "raven_chat_bridge.native_reader.resolve_native_image_reference",
        "raven_chat_bridge.native_reader.read_native_image",
        "raven_chat_bridge.native_reader.native_history_window",
        "raven_chat_bridge.native_reader.native_conversation",
        "raven_chat_bridge.native_reader.native_history_page",
        # M13: the signed LMS reads.  Their bodies are a few hundred bytes;
        # ``lms_file``'s bound is on its request, not on its binary answer.
        "raven_chat_bridge.lms_access.authorize_lms_lessons",
        "raven_chat_bridge.native_reader.library_identity",
        "raven_chat_bridge.lms_read.lms_catalog",
        "raven_chat_bridge.lms_read.lms_lesson_content",
        "raven_chat_bridge.lms_read.lms_file",
    }
)
S2S_POST_PATHS = frozenset(
    f"{prefix}{method}"
    for prefix in ("/api/method/", "/api/v1/method/", "/api/v2/method/")
    for method in S2S_METHODS
)

StartResponse = Callable[[str, list[tuple[str, str]]], Any]
WsgiApp = Callable[[dict[str, Any], StartResponse], Iterable[bytes]]


def wrap_wsgi_app(app: WsgiApp, *, max_body_bytes: int = MAX_S2S_BODY_BYTES) -> WsgiApp:
    """Return a narrow, pre-parse limiter for bridge S2S methods only."""
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be positive")

    if not callable(app):
        raise TypeError("WSGI application must be callable")
    existing_limit = getattr(app, "_raven_s2s_guard_limit", None)
    if existing_limit is not None:
        if existing_limit != max_body_bytes:
            raise ValueError("existing S2S guard has a different body limit")
        return app

    def guarded(environ: dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
        if not _is_signed_bridge_post(environ):
            return app(environ, start_response)
        if not _bound_request_body(environ, max_body_bytes):
            return _rejected(start_response, "413 Payload Too Large")
        return app(environ, start_response)

    guarded._raven_s2s_guard_limit = max_body_bytes
    return guarded


def _is_signed_bridge_post(environ: dict[str, Any]) -> bool:
    if environ.get("REQUEST_METHOD", "").upper() != "POST":
        return False
    path = str(environ.get("PATH_INFO", "")).rstrip("/") or "/"
    if path in S2S_POST_PATHS:
        return True
    # Frappe's deprecated cmd route dispatches before normal path routing.  A
    # query-string cmd is visible pre-parse, so it receives the same bound.
    # JSON-body cmd aliases cannot be identified without parsing arbitrary
    # general Raven JSON; they remain a contract-migration requirement.
    raw_query = str(environ.get("QUERY_STRING", ""))
    if len(raw_query) > 4_096:
        return False
    try:
        commands = [value for key, value in parse_qsl(raw_query, keep_blank_values=True, max_num_fields=16) if key == "cmd"]
    except ValueError:
        return False
    return len(commands) == 1 and commands[0] in S2S_METHODS


def _bound_request_body(environ: dict[str, Any], limit: int) -> bool:
    """Reject an oversized/indeterminate body before the wrapped app sees it."""
    raw_content_length = environ.get("CONTENT_LENGTH")
    if raw_content_length not in (None, ""):
        try:
            content_length = int(str(raw_content_length))
        except ValueError:
            return False
        if content_length < 0 or content_length > limit:
            return False

    # Gunicorn also marks ordinary input as terminated. Missing length is
    # allowed only for explicitly chunked input, never an unframed POST.
    if raw_content_length in (None, "") and str(environ.get("HTTP_TRANSFER_ENCODING", "")).lower() != "chunked":
        return False

    # Gunicorn marks chunked/terminated input.  Do not trust a supplied small
    # Content-Length in that mode: buffer only the allowed body plus one
    # sentinel byte before Frappe gets a chance to parse it.
    if environ.get("wsgi.input_terminated") is True:
        stream = environ.get("wsgi.input")
        if stream is None:
            return False
        try:
            bounded = LimitedStream(stream, limit + 1, is_max=True).read(limit + 1)
        except RequestEntityTooLarge:
            return False
        if len(bounded) > limit:
            return False
        environ["wsgi.input"] = BytesIO(bounded)
        environ["CONTENT_LENGTH"] = str(len(bounded))
        return True

    # A normal WSGI request must have a finite declared length.  We do not read
    # it here; the server supplies exactly that bounded stream to Frappe.
    return raw_content_length not in (None, "")


def _rejected(start_response: StartResponse, status: str) -> Iterable[bytes]:
    start_response(status, [("Content-Length", "0"), ("Cache-Control", "no-store")])
    return [b""]


# Optional isolated-ingress entrypoint. It is staged only and is not wired into
# the current Bench Procfile. The import remains lazy so the narrow wrapper can
# be unit-tested without loading a Frappe site or database.
_runtime_application: WsgiApp | None = None


def application(environ: dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
    global _runtime_application
    if _runtime_application is None:
        from frappe.app import application as frappe_application

        _runtime_application = wrap_wsgi_app(frappe_application)
    return _runtime_application(environ, start_response)
