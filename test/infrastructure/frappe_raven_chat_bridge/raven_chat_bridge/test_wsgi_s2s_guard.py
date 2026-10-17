"""Tests for the bridge's pre-Frappe signed body limiter."""

from __future__ import annotations

from io import BytesIO
import sys
from types import ModuleType
from typing import Any

# The production Bench includes Werkzeug.  The repository unit environment is
# intentionally dependency-light, so provide only its LimitedStream surface.
if "werkzeug.wsgi" not in sys.modules:
    werkzeug = ModuleType("werkzeug")
    exceptions = ModuleType("werkzeug.exceptions")
    wsgi = ModuleType("werkzeug.wsgi")

    class RequestEntityTooLarge(Exception):
        pass

    class LimitedStream:
        def __init__(self, stream, limit, *, is_max=False):
            self.stream, self.limit, self.position = stream, limit, 0

        def read(self, size=-1):
            permitted = self.limit - self.position
            if size < 0 or size > permitted:
                size = permitted
            data = self.stream.read(size)
            self.position += len(data)
            return data

    exceptions.RequestEntityTooLarge = RequestEntityTooLarge
    wsgi.LimitedStream = LimitedStream
    sys.modules.update({"werkzeug": werkzeug, "werkzeug.exceptions": exceptions, "werkzeug.wsgi": wsgi})

from infrastructure.frappe_raven_chat_bridge.raven_chat_bridge.wsgi_s2s_guard import (
    MAX_S2S_BODY_BYTES,
    S2S_POST_PATHS,
    wrap_wsgi_app,
)


def _environ(path: str, *, body: bytes = b"", content_length: str | None = None, chunked: bool = False) -> dict[str, Any]:
    environ: dict[str, Any] = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": path,
        "wsgi.input": BytesIO(body),
    }
    if content_length is not None:
        environ["CONTENT_LENGTH"] = content_length
    if chunked:
        environ["wsgi.input_terminated"] = True
    return environ


def _status_and_body(app, environ: dict[str, Any]) -> tuple[str, bytes]:
    status: list[str] = []

    def start_response(value: str, _headers) -> None:
        status.append(value)

    body = b"".join(app(environ, start_response))
    return status[0] if status else "", body


def test_all_owned_s2s_paths_are_explicit() -> None:
    assert S2S_POST_PATHS == {
        "/api/method/raven_chat_bridge.api.native_browser_context",
        "/api/method/raven_chat_bridge.api.native_browser_submit_envelope",
        "/api/method/raven_chat_bridge.api.native_browser_pending_handoffs",
        "/api/method/raven_chat_bridge.api.acknowledge_browser_acceptance",
        "/api/method/raven_chat_bridge.api.save_browser_library_selection",
        "/api/method/raven_chat_bridge.api.native_browser_pdf_attachments",
        "/api/method/raven_chat_bridge.api.read_browser_private_pdf",
        "/api/method/raven_chat_bridge.api.native_browser_library_preference",
        "/api/v1/method/raven_chat_bridge.api.native_browser_context",
        "/api/v1/method/raven_chat_bridge.api.native_browser_submit_envelope",
        "/api/v1/method/raven_chat_bridge.api.native_browser_pending_handoffs",
        "/api/v1/method/raven_chat_bridge.api.acknowledge_browser_acceptance",
        "/api/v1/method/raven_chat_bridge.api.save_browser_library_selection",
        "/api/v1/method/raven_chat_bridge.api.native_browser_pdf_attachments",
        "/api/v1/method/raven_chat_bridge.api.read_browser_private_pdf",
        "/api/v1/method/raven_chat_bridge.api.native_browser_library_preference",
        "/api/v2/method/raven_chat_bridge.api.native_browser_context",
        "/api/v2/method/raven_chat_bridge.api.native_browser_submit_envelope",
        "/api/v2/method/raven_chat_bridge.api.native_browser_pending_handoffs",
        "/api/v2/method/raven_chat_bridge.api.acknowledge_browser_acceptance",
        "/api/v2/method/raven_chat_bridge.api.save_browser_library_selection",
        "/api/v2/method/raven_chat_bridge.api.native_browser_pdf_attachments",
        "/api/v2/method/raven_chat_bridge.api.read_browser_private_pdf",
        "/api/v2/method/raven_chat_bridge.api.native_browser_library_preference",
        "/api/method/raven_chat_bridge.events.deliver_job_result",
        "/api/method/raven_chat_bridge.native_reader.resolve_native_source",
        "/api/method/raven_chat_bridge.native_reader.native_history_window",
        "/api/method/raven_chat_bridge.native_reader.native_conversation",
        "/api/method/raven_chat_bridge.native_reader.native_history_page",
        "/api/method/raven_chat_bridge.lms_read.lms_catalog",
        "/api/method/raven_chat_bridge.lms_read.lms_lesson_content",
        "/api/method/raven_chat_bridge.lms_read.lms_file",
        "/api/v1/method/raven_chat_bridge.events.deliver_job_result",
        "/api/v1/method/raven_chat_bridge.native_reader.resolve_native_source",
        "/api/v1/method/raven_chat_bridge.native_reader.native_history_window",
        "/api/v1/method/raven_chat_bridge.native_reader.native_conversation",
        "/api/v1/method/raven_chat_bridge.native_reader.native_history_page",
        "/api/v1/method/raven_chat_bridge.lms_read.lms_catalog",
        "/api/v1/method/raven_chat_bridge.lms_read.lms_lesson_content",
        "/api/v1/method/raven_chat_bridge.lms_read.lms_file",
        "/api/v2/method/raven_chat_bridge.events.deliver_job_result",
        "/api/v2/method/raven_chat_bridge.native_reader.resolve_native_source",
        "/api/v2/method/raven_chat_bridge.native_reader.native_history_window",
        "/api/v2/method/raven_chat_bridge.native_reader.native_conversation",
        "/api/v2/method/raven_chat_bridge.native_reader.native_history_page",
        "/api/v2/method/raven_chat_bridge.lms_read.lms_catalog",
        "/api/v2/method/raven_chat_bridge.lms_read.lms_lesson_content",
        "/api/v2/method/raven_chat_bridge.lms_read.lms_file",
    }


def test_oversized_content_length_is_rejected_before_frappe() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    status, body = _status_and_body(
        wrap_wsgi_app(app),
        _environ(next(iter(S2S_POST_PATHS)), content_length=str(MAX_S2S_BODY_BYTES + 1)),
    )
    assert status == "413 Payload Too Large"
    assert body == b""
    assert not called


def test_versioned_and_trailing_method_aliases_are_rejected_before_frappe() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    status, _ = _status_and_body(
        wrap_wsgi_app(app),
        _environ("/api/v1/method/raven_chat_bridge.events.deliver_job_result/", content_length=str(MAX_S2S_BODY_BYTES + 1)),
    )
    assert status == "413 Payload Too Large"
    assert not called


def test_query_cmd_alias_is_rejected_before_frappe() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    environ = _environ("/", content_length=str(MAX_S2S_BODY_BYTES + 1))
    environ["QUERY_STRING"] = "cmd=raven_chat_bridge.events.deliver_job_result"
    status, _ = _status_and_body(wrap_wsgi_app(app), environ)
    assert status == "413 Payload Too Large"
    assert not called


def test_chunked_oversized_body_is_rejected_before_frappe() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    status, _ = _status_and_body(
        wrap_wsgi_app(app),
        _environ(next(iter(S2S_POST_PATHS)), body=b"x" * (MAX_S2S_BODY_BYTES + 1), chunked=True),
    )
    assert status == "413 Payload Too Large"
    assert not called


def test_chunked_physical_body_cannot_exceed_a_declared_small_length() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    environ = _environ(next(iter(S2S_POST_PATHS)), body=b"x" * (MAX_S2S_BODY_BYTES + 1), content_length="1", chunked=True)
    status, _ = _status_and_body(wrap_wsgi_app(app), environ)
    assert status == "413 Payload Too Large"
    assert not called


def test_bounded_chunked_body_is_replayed_to_frappe() -> None:
    body = b'{"signed":"body"}'

    def app(environ, start_response):
        start_response("200 OK", [])
        return [environ["wsgi.input"].read()]

    status, received = _status_and_body(
        wrap_wsgi_app(app),
        _environ(next(iter(S2S_POST_PATHS)), body=body, chunked=True),
    )
    assert status == "200 OK"
    assert received == body


def test_missing_length_without_terminated_stream_is_rejected() -> None:
    called = False

    def app(_environ, _start_response):
        nonlocal called
        called = True
        return [b"unexpected"]

    status, _ = _status_and_body(wrap_wsgi_app(app), _environ(next(iter(S2S_POST_PATHS))))
    assert status == "413 Payload Too Large"
    assert not called


def test_regular_raven_route_is_not_limited_by_bridge_guard() -> None:
    body = b"x" * (MAX_S2S_BODY_BYTES + 1)

    def app(environ, start_response):
        start_response("200 OK", [])
        return [environ["wsgi.input"].read()]

    status, received = _status_and_body(wrap_wsgi_app(app), _environ("/api/method/raven.api.chat_stream.get_messages", body=body))
    assert status == "200 OK"
    assert received == body
