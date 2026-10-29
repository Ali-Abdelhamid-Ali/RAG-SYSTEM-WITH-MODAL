"""``POST /v1/admin/lms-sync/notify``: the bridge's signed LMS change notice (M13, T13).

Driven at ASGI level through the real ``SignedServiceAuthMiddleware`` (a
``TestClient`` is an ``httpx.Client``, which the network guard below forbids),
with an in-memory replay store and no database, Redis or network.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from scr.integrations.lms_contract import LmsSyncNotice
from scr.integrations.lms_sync_api import (
    LMS_SYNC_NOTIFY_PATH,
    LMS_SYNC_PRINCIPAL_ENV,
    install_lms_sync_routes,
)
from scr.integrations.service_auth import (
    LMS_SYNC_NOTICE_MAX_BYTES,
    SignedServiceAuthMiddleware,
    _route_policy,
)
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)
from scr.stores.library.lms_sync_ports import LmsSyncRequester


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("HTTP must not run"))
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **k: pytest.fail("HTTP must not run"))


AUTHORITY = "rag-chat-api:8080"
SITE = "raven.localhost"
PRINCIPAL = "lms-sync@service.invalid"
STUDENT = "student.one@example.invalid"
LIBRARY_ADMIN_KEY = ServiceKey(key_id="library-admin-a", purpose=ServicePurpose.LIBRARY_ADMIN, site=SITE, secret=b"l" * 32)
ADMIN_KEY = ServiceKey(key_id="admin-a", purpose=ServicePurpose.ADMIN, site=SITE, secret=b"a" * 32)
LIBRARY_KEY = ServiceKey(key_id="library-a", purpose=ServicePurpose.LIBRARY, site=SITE, secret=b"b" * 32)
NOTICE = {"doctype": "Course Lesson", "name": "lesson-0001", "event": "update", "modified": "2026-10-12T09:30:00.000000Z"}


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


class _Recorder:
    def __init__(self) -> None:
        self.notices: list[LmsSyncNotice] = []

    def request(self, notice: LmsSyncNotice) -> None:
        self.notices.append(notice)


class _Broken:
    def request(self, notice: LmsSyncNotice) -> None:
        raise RuntimeError("queue is down")


def _app(*, requester: object | None = None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    install_lms_sync_routes(app)
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority=AUTHORITY,
        keys=(LIBRARY_ADMIN_KEY, ADMIN_KEY, LIBRARY_KEY),
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site=SITE, service_token="x" * 32)
    if requester is not None:
        app.state.lms_sync_requester = requester
    return app


def _body(payload: object) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _signed(body: bytes, *, key: ServiceKey = LIBRARY_ADMIN_KEY, owner: str | None = PRINCIPAL,
            channel: str | None = None, path: str = LMS_SYNC_NOTIFY_PATH) -> dict[str, str]:
    return sign_http_request(
        ServiceAuthRequest(
            method="POST", scheme="http", authority=AUTHORITY, path=path, query="",
            headers={"content-type": "application/json"}, body=body,
        ),
        key=key, owner_user_id=owner, channel_id=channel, nonce=uuid4().hex, created=datetime.now(UTC),
    )


def _drive(app, body: bytes, headers: dict[str, str] | None = None, *, path: str = LMS_SYNC_NOTIFY_PATH) -> tuple[int, dict]:
    merged = {"content-type": "application/json", "content-length": str(len(body))}
    merged.update({name.lower(): value for name, value in (headers or {}).items()})
    raw = [(b"host", AUTHORITY.encode("ascii"))]
    for name, value in merged.items():
        raw.append((name.encode("ascii"), value.encode("latin-1")))
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode("ascii"),
        "query_string": b"", "root_path": "", "headers": raw,
        "client": ("127.0.0.1", 50000), "server": ("rag-chat-api", 8080),
    }
    messages: list[dict] = []
    delivered = [False]

    async def receive() -> dict:
        if delivered[0]:
            return {"type": "http.disconnect"}
        delivered[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(message for message in messages if message["type"] == "http.response.start")
    payload = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
    return start["status"], (json.loads(payload) if payload else {})


@pytest.fixture
def principal(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(LMS_SYNC_PRINCIPAL_ENV, PRINCIPAL)
    return PRINCIPAL


def test_the_route_is_library_admin_owner_only_before_the_admin_catch_all() -> None:
    policy = _route_policy({"path": LMS_SYNC_NOTIFY_PATH})
    assert policy is not None
    assert policy.purpose is ServicePurpose.LIBRARY_ADMIN
    assert policy.require_owner and policy.allow_owner_without_channel and not policy.require_owner_channel
    assert policy.maximum_bytes == LMS_SYNC_NOTICE_MAX_BYTES < MAX_SIGNED_BODY_BYTES
    # The neighbours keep their own purposes.
    assert _route_policy({"path": "/v1/admin/identity-retirements"}).purpose is ServicePurpose.ADMIN
    assert _route_policy({"path": "/v1/admin/academic-resources"}).purpose is ServicePurpose.LIBRARY_ADMIN
    assert _route_policy({"path": "/v1/admin/lms-syncx"}).purpose is ServicePurpose.ADMIN


def test_a_principal_signed_notice_is_accepted_and_handed_to_the_requester(principal: str) -> None:
    recorder = _Recorder()
    assert isinstance(recorder, LmsSyncRequester)
    app = _app(requester=recorder)
    body = _body(NOTICE)

    status, payload = _drive(app, body, _signed(body))

    assert (status, payload) == (202, {"accepted": True})
    assert recorder.notices == [LmsSyncNotice.model_validate(NOTICE)]


def test_many_notices_in_a_row_are_each_accepted_and_the_requester_merges_them(principal: str) -> None:
    recorder = _Recorder()
    app = _app(requester=recorder)
    statuses = []
    for index in range(12):
        body = _body({**NOTICE, "name": f"lesson-{index % 3}"})
        statuses.append(_drive(app, body, _signed(body))[0])

    assert statuses == [202] * 12
    # The route does no merging of its own: every notice reaches the requester.
    assert len(recorder.notices) == 12


@pytest.mark.parametrize(
    "notice",
    [
        {"doctype": "File", "name": "f8a1c2", "event": "insert", "modified": "2026-10-12T09:30:00Z"},
        {"doctype": "LMS Course", "name": "anatomy-1", "event": "delete", "modified": "2026-10-12T12:30:00+03:00"},
        {"doctype": "Course Chapter", "name": "chapter-7", "event": "insert", "modified": "2026-10-12T09:30:00Z"},
    ],
)
def test_every_notified_doctype_is_accepted(principal: str, notice: dict) -> None:
    recorder = _Recorder()
    body = _body(notice)
    assert _drive(_app(requester=recorder), body, _signed(body))[0] == 202
    assert recorder.notices[0].doctype == notice["doctype"]
    assert recorder.notices[0].modified.utcoffset().total_seconds() == 0


def test_without_a_requester_the_route_fails_closed_as_503(principal: str) -> None:
    body = _body(NOTICE)
    status, payload = _drive(_app(), body, _signed(body))
    assert status == 503 and payload["detail"] == "lms_sync_unavailable"


def test_a_requester_that_raises_is_a_503_not_a_500(principal: str) -> None:
    body = _body(NOTICE)
    status, payload = _drive(_app(requester=_Broken()), body, _signed(body))
    assert status == 503 and payload["detail"] == "lms_sync_unavailable"
    assert "queue is down" not in json.dumps(payload)


@pytest.mark.parametrize("configured", [None, "", "lms-sync@example.com", "Lms-Sync@service.invalid", " lms-sync@service.invalid x"])
def test_an_api_without_a_well_formed_principal_accepts_nothing(monkeypatch: pytest.MonkeyPatch, configured) -> None:
    if configured is None:
        monkeypatch.delenv(LMS_SYNC_PRINCIPAL_ENV, raising=False)
    else:
        monkeypatch.setenv(LMS_SYNC_PRINCIPAL_ENV, configured)
    recorder = _Recorder()
    body = _body(NOTICE)
    status, payload = _drive(_app(requester=recorder), body, _signed(body))
    assert status == 503 and payload["detail"] == "lms_sync_not_configured"
    assert recorder.notices == []


def test_an_unsigned_notice_is_401_before_its_body_is_read(principal: str) -> None:
    recorder = _Recorder()
    status, _ = _drive(_app(requester=recorder), _body(NOTICE))
    assert status == 401
    assert recorder.notices == []


@pytest.mark.parametrize(
    "key, owner, channel",
    [
        (ADMIN_KEY, PRINCIPAL, None),  # the separate administrator purpose
        (LIBRARY_KEY, PRINCIPAL, None),  # the student library purpose
        (LIBRARY_ADMIN_KEY, None, None),  # no owner claim
        (LIBRARY_ADMIN_KEY, PRINCIPAL, "dm-channel-1"),  # not owner-only
    ],
)
def test_a_wrong_purpose_or_claim_shape_is_401(principal: str, key, owner, channel) -> None:
    recorder = _Recorder()
    body = _body(NOTICE)
    status, _ = _drive(_app(requester=recorder), body, _signed(body, key=key, owner=owner, channel=channel))
    assert status == 401
    assert recorder.notices == []


@pytest.mark.parametrize("owner", [STUDENT, "other-sync@service.invalid", "lms-sync@service.invalid.evil"])
def test_any_owner_other_than_the_principal_is_403(principal: str, owner: str) -> None:
    recorder = _Recorder()
    body = _body(NOTICE)
    status, payload = _drive(_app(requester=recorder), body, _signed(body, owner=owner))
    assert status == 403 and payload["detail"] == "forbidden"
    assert owner not in json.dumps(payload)
    assert recorder.notices == []


def test_the_owner_is_checked_before_the_body_is_validated(principal: str) -> None:
    body = _body({"doctype": "Raven Message", "name": "x"})
    assert _drive(_app(requester=_Recorder()), body, _signed(body, owner=STUDENT))[0] == 403


@pytest.mark.parametrize(
    "payload",
    [
        {**NOTICE, "extra": 1},
        {**NOTICE, "event": "rename"},
        {**NOTICE, "doctype": "Raven Message"},
        {**NOTICE, "modified": "2026-10-12T09:30:00"},  # naive
        {**NOTICE, "name": "lesson\n"},
        {**NOTICE, "name": ""},
        {key: value for key, value in NOTICE.items() if key != "modified"},
        [NOTICE],
    ],
)
def test_a_body_that_is_not_exactly_a_notice_is_422(principal: str, payload) -> None:
    recorder = _Recorder()
    body = _body(payload)
    # The composed app's handler turns this into the canonical, echo-free
    # ``validation_error`` envelope (pinned by the api_flow journey step).
    status, _ = _drive(_app(requester=recorder), body, _signed(body))
    assert status == 422
    assert recorder.notices == []


def test_an_oversized_notice_is_refused_before_it_is_read(principal: str) -> None:
    recorder = _Recorder()
    body = _body({**NOTICE, "name": "x" * (LMS_SYNC_NOTICE_MAX_BYTES + 1)})
    status, _ = _drive(_app(requester=recorder), body, _signed(body))
    assert status == 413
    assert recorder.notices == []
