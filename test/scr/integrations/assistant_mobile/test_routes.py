"""The three routes at the ASGI level: header-only auth, Frappe-shaped errors (WS3).

The port adapters and the service wiring moved to ``composition.py`` in
review-fix-a; their tests are ``test_composition.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest
from fastapi import FastAPI

from scr.integrations.assistant_mobile.files import MobileFile, MobileFiles
from scr.integrations.assistant_mobile.routes import ASSISTANT_MOBILE_FILES_STATE, ASSISTANT_MOBILE_SERVICE_STATE, router
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.shared.student_principal import StudentPrincipal
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission, RetirementHttpBarrierMiddleware


def _call(app, method: str, path: str, *, body: bytes = b"", headers: dict[str, str] | None = None, query: str = ""):
    sent: list[dict] = []
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    raw = [(name.lower().encode(), value.encode()) for name, value in (headers or {}).items()]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path,
        "raw_path": path.encode(), "query_string": query.encode(), "headers": raw, "scheme": "http",
        "server": ("testserver", 80), "client": ("testclient", 1), "root_path": "", "app": app,
    }
    anyio.run(app, scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    payload = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), json.loads(payload), reads


class StubService(AssistantMobileService):
    """The real class (the route checks it), every method stubbed."""

    def __init__(self, *, identify=None, ask=None, client_ip_header: str = "", trusted_hops: int = 1) -> None:
        self._identify, self._ask, self.calls = identify, ask, []
        self.selection_factory = lambda request: None
        self.settings = AssistantMobileSettings(client_ip_header=client_ip_header, client_ip_trusted_hops=trusted_hops)
        self.addresses: list[str] = []

    async def identify(self, token, *, client_ip, require_epoch=False):
        self.calls.append(("identify", token))
        self.addresses.append(client_ip)
        if isinstance(self._identify, Exception):
            raise self._identify
        return StudentPrincipal(
            sub="student@example.invalid", role="student", channel="mobile", client_id="eye_college_mobile",
            expires_at=None, identity_epoch="a" * 64,
        )

    async def ask(self, owner, body, *, selections, images=(), identity_epoch=None):
        self.ask_epoch = identity_epoch
        self.calls.append(("ask", owner, body) if not images else ("ask", owner, body, images))
        if isinstance(self._ask, Exception):
            raise self._ask
        return {"message": {"data": {"status": "answered"}, "meta": {"server_time": "x"}}}

    async def turn(self, owner, request_id, *, conversation_id=None, wait=None):
        if conversation_id is not None or wait is not None:
            return {"message": {"data": {"request_id": request_id, "conversation_id": conversation_id, "wait": wait},
                                "meta": {}}}
        raise MobileRefusal(404, "Turn not found.")

    async def turns(self, owner, *, limit, before, course=None, conversation_id=None, general=None):
        return {"message": {"data": {"turns": [], "limit": limit, "before": before, "course": course,
                                     "conversation_id": conversation_id, "general": general}, "meta": {}}}

    def status(self):
        return {"message": {"data": {"assistant_grounded": True}, "meta": {}}}

    async def conversations(self, owner, *, course, limit, before):
        if course is None:
            raise MobileRefusal(417, "course is required.")
        return {"message": {"data": {"conversations": [], "course": course, "limit": limit, "before": before,
                                     "owner": owner}, "meta": {}}}


class _AdmissionBarrier:
    """Record the authenticated identity and release after the ASGI response."""
    def __init__(self):
        self.calls = []
        self.closed = 0

    def acquire_worker(self, *, site, owner_user_id, identity_epoch):
        self.calls.append((site, owner_user_id, identity_epoch))
        return SimpleNamespace(close=self._close)

    def _close(self):
        self.closed += 1


def _app(service=None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RetirementHttpBarrierMiddleware)
    app.state.retirement_http_configured = True
    app.state.retirement_http_barrier = _AdmissionBarrier()
    app.state.retirement_http_admission = RetirementHttpAdmission()
    app.state.raven_chat_settings = SimpleNamespace(site='synthetic.test')
    app.state.raven_chat_session_factory = lambda: None
    app.include_router(router)
    setattr(app.state, ASSISTANT_MOBILE_SERVICE_STATE, service)
    return app


AUTH = {"authorization": "Bearer token-1", "content-type": "application/json"}


@pytest.mark.parametrize("headers", [{}, {"authorization": "Basic abc"}, {"authorization": "Bearer "}])
def test_no_bearer_token_is_401_before_any_body_byte(headers) -> None:
    service = StubService()
    status, _, body, reads = _call(_app(service), "POST", "/v1/assistant/ask", body=b'{"x":1}', headers=headers)
    assert (status, body["exc_type"]) == (401, "AuthenticationError")
    assert reads == 0 and service.calls == []


def test_a_refused_token_is_401_and_the_body_is_never_read() -> None:
    service = StubService(identify=MobileRefusal(401, "Not permitted"))
    status, _, body, reads = _call(_app(service), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert (status, body["exc_type"], reads) == (401, "AuthenticationError", 0)
    assert json.loads(json.loads(body["_server_messages"])[0]) == {"message": "Not permitted"}


def test_an_unconfigured_service_is_503_after_the_token_check() -> None:
    status, headers, body, _ = _call(_app(None), "GET", "/v1/assistant/turns", headers=AUTH)
    assert (status, body["exc_type"], headers[b"retry-after"]) == (503, "ServiceUnavailableError", b"1")
    status, _, body, _ = _call(_app(None), "GET", "/v1/assistant/turns")
    assert status == 401


def test_an_identity_outage_is_503() -> None:
    status, _, body, _ = _call(_app(StubService(identify=MobileUnavailable("down"))), "GET", "/v1/assistant/turns", headers=AUTH)
    assert (status, body["exc_type"]) == (503, "ServiceUnavailableError")


def test_ask_hands_the_raw_body_to_the_service() -> None:
    service = StubService()
    app = _app(service)
    status, _, body, _ = _call(app, "POST", "/v1/assistant/ask", body=b'{"q":1}', headers=AUTH)
    assert app.state.retirement_http_barrier.calls == [("synthetic.test", "student@example.invalid", "a" * 64)]
    assert app.state.retirement_http_barrier.closed == 1
    assert status == 200 and body["message"]["data"]["status"] == "answered"
    assert service.calls[-1] == ("ask", "student@example.invalid", b'{"q":1}')
    assert service.ask_epoch == "a" * 64


def test_an_oversized_body_is_417_not_413_or_422() -> None:
    headers = {**AUTH, "content-length": str(64 * 1024)}
    status, _, body, _ = _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"{}", headers=headers)
    assert (status, body["exc_type"]) == (417, "ValidationError")


@pytest.mark.parametrize(("error", "status", "exc_type"), [
    (MobileRefusal(417, "Invalid request."), 417, "ValidationError"),
    (MobileRefusal(403, "no"), 403, "PermissionError"),
    (MobileRefusal(429, "slow"), 429, "TooManyRequestsError"),
    (MobileUnavailable("queue"), 503, "ServiceUnavailableError"),
])
def test_service_errors_leave_frappe_shaped(error, status, exc_type) -> None:
    got, _, body, _ = _call(_app(StubService(ask=error)), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert (got, set(body), body["exc_type"]) == (status, {"exc_type", "_server_messages"}, exc_type)


def test_the_conversation_list_reaches_the_service_on_the_students_bearer() -> None:
    """M1: query values reach the service unparsed; a refusal is Frappe-shaped; no bearer, no call."""

    service = StubService()
    app = _app(service)
    status, _, body, _ = _call(app, "GET", "/v1/assistant/conversations", headers=AUTH,
                               query="course=C1&limit=5&before=default")
    assert status == 200 and body["message"]["data"] == {
        "conversations": [], "course": "C1", "limit": "5", "before": "default", "owner": "student@example.invalid"}
    status, _, body, _ = _call(app, "GET", "/v1/assistant/conversations", headers=AUTH)
    assert (status, body["exc_type"]) == (417, "ValidationError")
    assert json.loads(json.loads(body["_server_messages"])[0])["message"] == "course is required."
    status, _, body, _ = _call(app, "GET", "/v1/assistant/conversations", query="course=C1")
    assert (status, body["exc_type"]) == (401, "AuthenticationError")


def test_turn_and_list_routes_reach_the_service() -> None:
    app = _app(StubService())
    status, _, body, _ = _call(app, "GET", f"/v1/assistant/turns/{uuid4()}", headers=AUTH)
    assert (status, body["exc_type"]) == (404, "DoesNotExistError")
    status, _, body, _ = _call(app, "GET", "/v1/assistant/turns", headers=AUTH, query="limit=abc&before=x")
    assert status == 200 and body["message"]["data"]["limit"] == "abc", "query values reach the service unparsed"
    status, _, body, _ = _call(app, "GET", "/v1/assistant/turns", headers=AUTH, query="course=C1")
    assert status == 200 and body["message"]["data"]["course"] == "C1"
    # W6: the conversation filter reaches the service on both reads.
    status, _, body, _ = _call(app, "GET", "/v1/assistant/turns", headers=AUTH, query="course=C1&conversation_id=c-1")
    assert status == 200 and body["message"]["data"]["conversation_id"] == "c-1"
    status, _, body, _ = _call(app, "GET", f"/v1/assistant/turns/{uuid4()}", headers=AUTH, query="conversation_id=c-2")
    assert status == 200 and body["message"]["data"]["conversation_id"] == "c-2"
    # 2026-11-10: the long-poll seconds and the general filter reach the service unparsed.
    status, _, body, _ = _call(app, "GET", f"/v1/assistant/turns/{uuid4()}", headers=AUTH, query="wait=15")
    assert status == 200 and body["message"]["data"]["wait"] == "15"
    status, _, body, _ = _call(app, "GET", "/v1/assistant/turns", headers=AUTH, query="general=true")
    assert status == 200 and body["message"]["data"]["general"] == "true"
    status, _, body, _ = _call(app, "GET", "/v1/assistant/status", headers=AUTH)
    assert status == 200 and body["message"]["data"] == {"assistant_grounded": True}
    status, _, body, _ = _call(app, "GET", "/v1/assistant/status")
    assert (status, body["exc_type"]) == (401, "AuthenticationError"), "status needs the student's bearer"


def test_the_routes_document_the_bearer_tag_and_the_417_body() -> None:
    schema = _app().openapi()
    operations = {(path, method) for path, methods in schema["paths"].items() for method in methods}
    assert operations == {("/v1/assistant/ask", "post"), ("/v1/assistant/turns/{request_id}", "get"),
                          ("/v1/assistant/turns", "get"), ("/v1/assistant/status", "get"),
                          ("/v1/assistant/files", "post"), ("/v1/assistant/files", "get"),
                          ("/v1/assistant/files/{file_id}", "delete"), ("/v1/assistant/courses", "get"),
                          ("/v1/assistant/courses/{course}/lessons", "get"),
                          ("/v1/assistant/conversations", "get")}
    ask = schema["paths"]["/v1/assistant/ask"]["post"]
    assert ask["tags"] == ["assistant-mobile"] and "417" in ask["responses"] and "422" not in ask["responses"]
    assert ask["requestBody"]["content"]["application/json"]["schema"]["additionalProperties"] is False


def test_a_throttled_address_is_429_in_the_frappe_shape_before_the_body() -> None:
    service = StubService(identify=MobileRefusal(429, "Too many failed attempts. Please wait and try again."))
    status, headers, body, reads = _call(_app(service), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert (status, set(body), body["exc_type"], reads) == (429, {"exc_type", "_server_messages"}, "TooManyRequestsError", 0)
    # Capacity review 2026-11-09: 60 s plus the jitter window.
    assert 60 <= int(headers[b"retry-after"]) <= 60 + service.settings.retry_jitter_seconds


def _client(app, headers, client):
    """``_call`` with a chosen socket peer."""

    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "path": "/v1/assistant/turns", "raw_path": b"/v1/assistant/turns", "query_string": b"",
        "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
        "scheme": "http", "server": ("testserver", 80), "client": client, "root_path": "", "app": app,
    }
    anyio.run(app, scope, receive, send)


@pytest.mark.parametrize(("setting", "extra", "expected"), [
    ("", {"x-real-ip": "198.51.100.4"}, "10.0.0.5"),                       # header ignored when not configured
    ("x-real-ip", {"x-real-ip": "198.51.100.4"}, "198.51.100.4"),          # the trusted header
    ("x-forwarded-for", {"x-forwarded-for": "1.2.3.4, 198.51.100.9"}, "198.51.100.9"),  # right-most entry
    ("x-real-ip", {"x-real-ip": "not-an-ip"}, "10.0.0.5"),                 # unparsable -> the peer
    ("x-real-ip", {}, "10.0.0.5"),                                         # missing -> the peer
])
def test_the_client_address_comes_from_the_trusted_header_else_the_peer(setting, extra, expected) -> None:
    service = StubService(client_ip_header=setting)
    _client(_app(service), {**AUTH, **extra}, ("10.0.0.5", 4321))
    assert service.addresses == [expected]


def test_behind_two_trusted_proxies_each_student_keeps_their_own_failed_check_budget() -> None:
    """Capacity plan 2026-11-09: the front proxy's address must not be every student's."""
    service = StubService(client_ip_header="x-forwarded-for", trusted_hops=2)
    for student in ("198.51.100.1", "198.51.100.2"):
        _client(_app(service), {**AUTH, "x-forwarded-for": f"{student}, 203.0.113.7"}, ("10.0.0.5", 4321))
    assert service.addresses == ["198.51.100.1", "198.51.100.2"]



# -- student files ---------------------------------------------------------------

class _Enrolled:
    def is_enrolled(self, *, owner_user_id, course):
        return course != "NOT-MINE"


class _FileGateway:
    def __init__(self) -> None:
        self.staged: list[dict] = []

    async def validate(self, **arguments):
        if arguments["filename"].endswith(".exe"):
            raise MobileRefusal(417, "The file was refused (type, size or name).")

    async def stage(self, **arguments):
        self.staged.append(arguments)
        return MobileFile(file_id=f"f{len(self.staged)}", filename=arguments["filename"],
                          content_type=arguments["content_type"], size_bytes=len(arguments["content"]),
                          status="processing", created_at=datetime(2026, 11, 3, tzinfo=UTC))

    async def page(self, **arguments):
        return [], None

    async def delete(self, **arguments):
        raise MobileRefusal(404, "File not found.")


def _multipart(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = "testboundary7d"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
             for name, value in fields.items()]
    for filename, content_type, content in files:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode() + content + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def _files_app(**settings):
    app = _app(StubService())
    gateway = _FileGateway()
    files = MobileFiles(settings=AssistantMobileSettings(**settings), enrollments=_Enrolled(),
                        gateway_factory=lambda request: gateway)
    setattr(app.state, ASSISTANT_MOBILE_FILES_STATE, files)
    return app, gateway


def test_an_upload_stages_every_file_and_answers_202() -> None:
    app, gateway = _files_app()
    request_id = str(uuid4())
    body, content_type = _multipart({"course": "C1", "request_id": request_id},
                                    [("a.pdf", "application/pdf", b"%PDF-1"), ("b.txt", "text/plain", b"hello")])
    status, _, data, _ = _call(app, "POST", "/v1/assistant/files", body=body,
                               headers={"authorization": "Bearer token-1", "content-type": content_type})
    assert status == 202, data
    files = data["message"]["data"]["files"]
    assert [item["filename"] for item in files] == ["a.pdf", "b.txt"] and {item["status"] for item in files} == {"processing"}
    assert [call["content"] for call in gateway.staged] == [b"%PDF-1", b"hello"]
    assert [call["idempotency_key"][-2:] for call in gateway.staged] == ["-0", "-1"]


def test_an_upload_refusals_are_frappe_shaped() -> None:
    app, gateway = _files_app(max_files_per_upload=1, file_max_bytes=4)
    headers = {"authorization": "Bearer token-1"}
    request_id = str(uuid4())
    too_many, ct = _multipart({"course": "C1", "request_id": request_id},
                              [("a.txt", "text/plain", b"a"), ("b.txt", "text/plain", b"b")])
    status, _, body, _ = _call(app, "POST", "/v1/assistant/files", body=too_many, headers={**headers, "content-type": ct})
    assert (status, body["exc_type"]) == (417, "ValidationError")
    too_big, ct = _multipart({"course": "C1", "request_id": request_id}, [("a.txt", "text/plain", b"12345")])
    status, _, body, _ = _call(app, "POST", "/v1/assistant/files", body=too_big, headers={**headers, "content-type": ct})
    assert (status, body["exc_type"]) == (417, "ValidationError")
    not_mine, ct = _multipart({"course": "NOT-MINE", "request_id": request_id}, [("a.txt", "text/plain", b"a")])
    status, _, body, _ = _call(app, "POST", "/v1/assistant/files", body=not_mine, headers={**headers, "content-type": ct})
    assert (status, body["exc_type"]) == (403, "PermissionError")
    assert gateway.staged == []
    status, _, body, _ = _call(app, "POST", "/v1/assistant/files", body=not_mine, headers={"content-type": ct})
    assert status == 401


@pytest.mark.parametrize("second", [
    ("run.exe", "application/octet-stream", b"MZ"),  # refused by the library's file check
    ("big.txt", "text/plain", b"123456789"),  # over the size limit
])
def test_one_refused_file_in_an_upload_stages_none(second) -> None:
    """Plan 1.3 (2026-11-10): every file is read and checked before any is staged."""
    app, gateway = _files_app(file_max_bytes=8)
    body, ct = _multipart({"course": "C1", "request_id": str(uuid4())}, [("a.pdf", "application/pdf", b"%PDF-1"), second])
    status, _, data, _ = _call(app, "POST", "/v1/assistant/files", body=body,
                               headers={"authorization": "Bearer token-1", "content-type": ct})
    assert (status, data["exc_type"]) == (417, "ValidationError")
    assert gateway.staged == []


def test_list_and_delete_routes_reach_the_files_use_case() -> None:
    app, _ = _files_app()
    status, _, body, _ = _call(app, "GET", "/v1/assistant/files", headers=AUTH, query="course=C1")
    assert status == 200 and body["message"]["data"]["files"] == []
    status, _, body, _ = _call(app, "DELETE", f"/v1/assistant/files/{uuid4()}", headers=AUTH)
    assert (status, body["exc_type"]) == (404, "DoesNotExistError")


def test_files_switched_off_answer_503() -> None:
    app, _ = _files_app(files_enabled=False)
    status, headers, body, _ = _call(app, "GET", "/v1/assistant/files", headers=AUTH, query="course=C1")
    assert (status, body["exc_type"]) == (503, "ServiceUnavailableError")



def test_a_multipart_ask_carries_the_fields_and_one_image() -> None:
    service = StubService()
    app = _app(service)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    boundary = "askboundary"
    # W6: ``conversation_id`` is one more plain form field.
    fields = {"course": "C1", "question": "What is this?", "request_id": str(uuid4()), "conversation_id": str(uuid4())}
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
             for k, v in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="x.png"\r\n'
                 "Content-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    status, _, data, _ = _call(app, "POST", "/v1/assistant/ask", body=body, headers={
        "authorization": "Bearer token-1", "content-type": f"multipart/form-data; boundary={boundary}"})
    assert status == 200, data
    [(_, owner, sent, images)] = [call for call in service.calls if call[0] == "ask"]
    assert json.loads(sent) == fields and images == (png,)


def test_an_unknown_assistant_path_or_method_answers_in_frappe_shape() -> None:
    """2026-11-03: the app parses one error shape on every /v1/assistant/ path."""
    from scr.integrations.assistant_mobile.routes import assistant_error_response

    for status, exc_type in ((404, "DoesNotExistError"), (405, "ValidationError"), (500, "ServerError")):
        response = assistant_error_response("/v1/assistant/nope", status)
        assert response is not None and response.status_code == status
        assert json.loads(response.body)["exc_type"] == exc_type
    assert assistant_error_response("/v1/health/ready", 404) is None
    assert assistant_error_response("/v1/assistant/turns", 409) is None


# --- capacity review 2026-11-09: jittered Retry-After (thundering herd) and the poll hint (B2) ----

def test_a_503_retry_after_is_spread_over_the_jitter_window() -> None:
    service = StubService(identify=MobileUnavailable("down", retry_after_seconds=2))
    seen = set()
    for _ in range(60):
        status, headers, _body, _ = _call(_app(service), "GET", "/v1/assistant/turns", headers=AUTH)
        assert status == 503
        seen.add(int(headers[b"retry-after"]))
    assert seen <= set(range(2, 2 + service.settings.retry_jitter_seconds + 1)) and len(seen) > 1
    service.settings = AssistantMobileSettings(retry_jitter_seconds=0)
    _status, headers, _body, _ = _call(_app(service), "GET", "/v1/assistant/turns", headers=AUTH)
    assert headers[b"retry-after"] == b"2", "no jitter configured: exactly the service's own delay"


def test_a_turn_still_in_progress_says_when_to_read_it_again_and_an_answer_does_not() -> None:
    class InProgress(StubService):
        async def ask(self, owner, body, *, selections, images=(), identity_epoch=None):
            return {"message": {"data": {"status": "request_in_progress"}, "meta": {}}}

    service = InProgress()
    service.settings = AssistantMobileSettings(poll_after_seconds=4, retry_jitter_seconds=0)
    status, headers, body, _ = _call(_app(service), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert status == 200 and body["message"]["data"]["status"] == "request_in_progress"
    assert headers[b"retry-after"] == b"4"
    status, headers, _body, _ = _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert status == 200 and b"retry-after" not in headers


# -- plan 2026-11-10 (phase 1): one ``mobile_refusal`` line per refusal, never text ----


QUESTION = "سؤال الطالب السري about the cornea"
TOKEN = "secret-token-abc123"


@pytest.fixture()
def refusal_lines(monkeypatch):
    from scr.integrations.assistant_mobile import routes

    lines: list[dict] = []
    monkeypatch.setattr(routes, "log_metric", lambda event, **fields: lines.append({"event": event, **fields}))
    return lines


def _assert_one_safe_line(lines, *, route_label, reason, status) -> None:
    from scr.observability import safe_field_value

    assert lines == [{"event": "mobile_refusal", "route_label": route_label, "refusal_reason": reason,
                      "http_status": status}]
    for key, value in lines[0].items():
        if key != "event":
            # The real field policy keeps each value as it is (no redaction).
            assert safe_field_value(key, value) == value, key
    rendered = json.dumps(lines)
    assert TOKEN not in rendered and "cornea" not in rendered and "example.invalid" not in rendered


@pytest.mark.parametrize(("headers", "reason"), [
    ({}, "token_missing"), ({"authorization": "Basic abc"}, "token_malformed"),
])
def test_a_missing_or_malformed_token_logs_its_reason(refusal_lines, headers, reason) -> None:
    status, *_ = _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"{}", headers=headers)
    assert status == 401
    _assert_one_safe_line(refusal_lines, route_label="assistant_ask", reason=reason, status=401)


@pytest.mark.parametrize(("error", "status", "reason"), [
    (MobileRefusal(401, "Not permitted", reason="token_expired"), 401, "token_expired"),
    (MobileRefusal(429, "slow", reason="auth_throttled"), 429, "auth_throttled"),
    (MobileUnavailable("down", reason="frappe_unavailable"), 503, "frappe_unavailable"),
])
def test_an_identity_refusal_logs_the_checks_reason(refusal_lines, error, status, reason) -> None:
    got, *_ = _call(_app(StubService(identify=error)), "GET", "/v1/assistant/turns", headers={"authorization": f"Bearer {TOKEN}"})
    assert got == status
    _assert_one_safe_line(refusal_lines, route_label="assistant_turns", reason=reason, status=status)


def test_an_unmounted_service_logs_service_not_mounted(refusal_lines) -> None:
    _call(_app(None), "GET", "/v1/assistant/status", headers=AUTH)
    _assert_one_safe_line(refusal_lines, route_label="assistant_status", reason="service_not_mounted", status=503)


@pytest.mark.parametrize(("error", "status", "reason"), [
    (MobileRefusal(403, "You are not enrolled in this course.", reason="not_enrolled"), 403, "not_enrolled"),
    (MobileRefusal(429, "Too many questions.", reason="rate_limited"), 429, "rate_limited"),
    (MobileRefusal(417, "A chosen lesson or file is not available.", reason="foreign_file"), 417, "foreign_file"),
    (MobileUnavailable("job queue full", reason="queue_full"), 503, "queue_full"),
    (MobileRefusal(417, "Invalid request."), 417, "refused"),
])
def test_an_ask_refusal_logs_its_reason_and_never_the_question(refusal_lines, error, status, reason) -> None:
    body = json.dumps({"question": QUESTION}).encode()
    got, *_ = _call(_app(StubService(ask=error)), "POST", "/v1/assistant/ask", body=body,
                    headers={"authorization": f"Bearer {TOKEN}", "content-type": "application/json"})
    assert got == status
    _assert_one_safe_line(refusal_lines, route_label="assistant_ask", reason=reason, status=status)


def test_an_oversized_or_broken_ask_body_logs_its_reason(refusal_lines) -> None:
    _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"{}", headers={**AUTH, "content-length": str(64 * 1024)})
    _assert_one_safe_line(refusal_lines, route_label="assistant_ask", reason="body_too_large", status=417)
    refusal_lines.clear()
    _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"garbage",
          headers={"authorization": "Bearer token-1", "content-type": "multipart/form-data; boundary=x"})
    _assert_one_safe_line(refusal_lines, route_label="assistant_ask", reason="invalid_multipart", status=417)


def test_turn_and_list_refusals_log_the_routes_label(refusal_lines) -> None:
    _call(_app(StubService()), "GET", f"/v1/assistant/turns/{uuid4()}", headers=AUTH)
    _assert_one_safe_line(refusal_lines, route_label="assistant_turn", reason="refused", status=404)
    refusal_lines.clear()
    _call(_app(StubService()), "GET", "/v1/assistant/conversations", headers=AUTH)
    _assert_one_safe_line(refusal_lines, route_label="assistant_conversations", reason="refused", status=417)


def test_file_refusals_log_their_reason(refusal_lines) -> None:
    app, _ = _files_app(max_files_per_upload=1, file_max_bytes=4)
    headers = {"authorization": "Bearer token-1"}
    request_id = str(uuid4())
    for files, course, status, reason in (
        ([("a.txt", "text/plain", b"a"), ("b.txt", "text/plain", b"b")], "C1", 417, "invalid_multipart"),
        ([("a.txt", "text/plain", b"12345")], "C1", 417, "file_too_large"),
        ([("a.txt", "text/plain", b"a")], "NOT-MINE", 403, "not_enrolled"),
    ):
        body, ct = _multipart({"course": course, "request_id": request_id}, files)
        refusal_lines.clear()
        got, *_ = _call(app, "POST", "/v1/assistant/files", body=body, headers={**headers, "content-type": ct})
        assert got == status
        _assert_one_safe_line(refusal_lines, route_label="assistant_files", reason=reason, status=status)
    refusal_lines.clear()
    _call(app, "DELETE", "/v1/assistant/files/not-a-uuid", headers=AUTH)
    _assert_one_safe_line(refusal_lines, route_label="assistant_file", reason="invalid_file_id", status=404)
    app, _ = _files_app(files_enabled=False)
    refusal_lines.clear()
    _call(app, "GET", "/v1/assistant/files", headers=AUTH, query="course=C1")
    _assert_one_safe_line(refusal_lines, route_label="assistant_files", reason="files_disabled", status=503)


def test_an_unknown_assistant_path_logs_a_fixed_label(refusal_lines) -> None:
    from scr.integrations.assistant_mobile.routes import assistant_error_response

    assistant_error_response("/v1/assistant/student-secret", 404)
    _assert_one_safe_line(refusal_lines, route_label="assistant_unknown", reason="route_not_found", status=404)
    refusal_lines.clear()
    assistant_error_response("/v1/assistant/ask", 405)
    _assert_one_safe_line(refusal_lines, route_label="assistant_ask", reason="method_not_allowed", status=405)
    refusal_lines.clear()
    assert assistant_error_response("/v1/health/ready", 404) is None and refusal_lines == []


def test_a_success_logs_no_refusal(refusal_lines) -> None:
    _call(_app(StubService()), "POST", "/v1/assistant/ask", body=b"{}", headers=AUTH)
    assert refusal_lines == []
