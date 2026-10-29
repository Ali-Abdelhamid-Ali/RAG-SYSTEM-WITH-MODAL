"""The three routes at the ASGI level: header-only auth, Frappe-shaped errors, wiring (WS3)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest
from fastapi import FastAPI, HTTPException

import scr.integrations.assistant_mobile.routes as routes
from scr.integrations.assistant_mobile.routes import (
    ASSISTANT_MOBILE_SERVICE_STATE,
    FrappeEnrollmentReader,
    LifecycleJobAcceptor,
    RequestSelectionResolver,
    build_assistant_mobile_service,
    install_assistant_mobile_routes,
)
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
from scr.integrations.frappe_rest.errors import FrappeUnavailable
from scr.integrations.raven_job_service import RavenJobQueueFull, RavenJobServiceError
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias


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

    def __init__(self, *, identify=None, ask=None) -> None:
        self._identify, self._ask, self.calls = identify, ask, []

    async def identify(self, token):
        self.calls.append(("identify", token))
        if isinstance(self._identify, Exception):
            raise self._identify
        return "student@example.invalid"

    async def ask(self, owner, body, *, selections):
        self.calls.append(("ask", owner, body))
        if isinstance(self._ask, Exception):
            raise self._ask
        return {"message": {"data": {"status": "answered"}, "meta": {"server_time": "x"}}}

    async def turn(self, owner, request_id):
        raise MobileRefusal(404, "Turn not found.")

    async def turns(self, owner, *, limit, before):
        return {"message": {"data": {"turns": [], "limit": limit, "before": before}, "meta": {}}}


def _app(service=None) -> FastAPI:
    app = FastAPI()
    install_assistant_mobile_routes(app)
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
    status, _, body, _ = _call(_app(service), "POST", "/v1/assistant/ask", body=b'{"q":1}', headers=AUTH)
    assert status == 200 and body["message"]["data"]["status"] == "answered"
    assert service.calls[-1] == ("ask", "student@example.invalid", b'{"q":1}')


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


def test_turn_and_list_routes_reach_the_service() -> None:
    app = _app(StubService())
    status, _, body, _ = _call(app, "GET", f"/v1/assistant/turns/{uuid4()}", headers=AUTH)
    assert (status, body["exc_type"]) == (404, "DoesNotExistError")
    status, _, body, _ = _call(app, "GET", "/v1/assistant/turns", headers=AUTH, query="limit=abc&before=x")
    assert status == 200 and body["message"]["data"]["limit"] == "abc", "query values reach the service unparsed"


def test_the_routes_document_the_bearer_tag_and_the_417_body() -> None:
    schema = _app().openapi()
    operations = {(path, method) for path, methods in schema["paths"].items() for method in methods}
    assert operations == {("/v1/assistant/ask", "post"), ("/v1/assistant/turns/{request_id}", "get"),
                          ("/v1/assistant/turns", "get")}
    ask = schema["paths"]["/v1/assistant/ask"]["post"]
    assert ask["tags"] == ["assistant-mobile"] and "417" in ask["responses"] and "422" not in ask["responses"]
    assert ask["requestBody"]["content"]["application/json"]["schema"]["additionalProperties"] is False


# -- the port adapters -----------------------------------------------------------


def test_enrolment_is_one_live_service_read_and_an_error_is_503() -> None:
    calls = []

    class Client:
        def list_enrollments(self, user, *, course=None, limit=500):
            calls.append((user, course, limit))
            return [{"course": course}] if course == "eye-anatomy" else []

    reader = FrappeEnrollmentReader(Client())
    assert reader.is_enrolled(owner_user_id="s", course="eye-anatomy") is True
    assert reader.is_enrolled(owner_user_id="s", course="other") is False
    assert calls == [("s", "eye-anatomy", 1), ("s", "other", 1)]

    class Down:
        def list_enrollments(self, *args, **kwargs):
            raise FrappeUnavailable("down")

    with pytest.raises(MobileUnavailable):
        FrappeEnrollmentReader(Down()).is_enrolled(owner_user_id="s", course="eye-anatomy")


def test_a_whole_course_and_a_lesson_resolve_through_the_existing_validators(monkeypatch) -> None:
    seen = []

    async def saved(request, *, owner_user_id, course_keys):
        seen.append(("course", owner_user_id, course_keys))
        return "whole-course"

    async def native(request, *, owner_user_id, course_ref, lesson_refs):
        seen.append(("lesson", owner_user_id, course_ref, lesson_refs))
        return "lesson"

    monkeypatch.setattr(routes, "resolve_saved_course_selection", saved)
    monkeypatch.setattr(routes, "resolve_native_library_selection", native)
    resolver = RequestSelectionResolver(object())
    assert anyio.run(lambda: resolver.resolve(owner_user_id="s", course="eye-anatomy", lesson=None)) == "whole-course"
    assert anyio.run(lambda: resolver.resolve(owner_user_id="s", course="eye-anatomy", lesson="cornea")) == "lesson"
    ref = canonical_lms_course_ref("eye-anatomy")
    assert seen == [("course", "s", (ref,)), ("lesson", "s", ref, (lms_node_alias("lesson", "cornea"),))]


@pytest.mark.parametrize(("status", "expected"), [(403, 403), (404, 417), (422, 417), (409, 417)])
def test_a_library_refusal_maps_onto_the_contract(monkeypatch, status, expected) -> None:
    async def refuse(request, **kwargs):
        raise HTTPException(status_code=status, detail="x")

    monkeypatch.setattr(routes, "resolve_native_library_selection", refuse)
    with pytest.raises(MobileRefusal) as refused:
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(owner_user_id="s", course="c", lesson="l"))
    assert refused.value.status_code == expected


def test_a_library_outage_is_503(monkeypatch) -> None:
    async def down(request, **kwargs):
        raise HTTPException(status_code=503, detail="library_identity_unavailable")

    monkeypatch.setattr(routes, "resolve_saved_course_selection", down)
    with pytest.raises(MobileUnavailable):
        anyio.run(lambda: RequestSelectionResolver(object()).resolve(owner_user_id="s", course="c", lesson=None))


def test_the_acceptor_uses_the_native_acceptance_use_case() -> None:
    job_id = uuid4()

    class JobService:
        def __init__(self, error=None):
            self.error, self.calls = error, []

        async def accept_verified_raven_source(self, source, **kwargs):
            self.calls.append((source, kwargs))
            if self.error is not None:
                raise self.error
            return SimpleNamespace(job_id=job_id)

    service = JobService()
    assert anyio.run(lambda: LifecycleJobAcceptor(service).accept("source", library_selection="sel")) == job_id
    assert service.calls == [("source", {"library_selection": "sel"})]
    with pytest.raises(MobileUnavailable):
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobQueueFull("full"))).accept("s", library_selection="x"))
    with pytest.raises(MobileRefusal):
        anyio.run(lambda: LifecycleJobAcceptor(JobService(RavenJobServiceError("conflict"))).accept("s", library_selection="x"))


def test_the_service_is_built_only_in_rest_mode_with_the_runtime(monkeypatch) -> None:
    app = FastAPI()
    legacy = SimpleNamespace(mode="legacy_bridge")
    monkeypatch.setattr(routes, "raven_integration_for", lambda _app: legacy)
    assert build_assistant_mobile_service(app) is None
    rest = SimpleNamespace(mode="rest", rest_client=lambda: SimpleNamespace())
    monkeypatch.setattr(routes, "raven_integration_for", lambda _app: rest)
    assert build_assistant_mobile_service(app) is None, "no chat runtime yet"
    app.state.raven_chat_settings = SimpleNamespace(site="college.test")
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_job_service = object()
    assert build_assistant_mobile_service(app) is None, "no library runtime"
    app.state.rag_library_runtime = object()
    service = build_assistant_mobile_service(app)
    assert isinstance(service, AssistantMobileService) and service.site == "college.test"
