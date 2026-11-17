"""``CHAT_API_AUTH_MODE=frappe_bearer`` for ``/v1/chats*`` (review-fix-a, 2026-11-01).

The gate proves the student's Frappe token before any body byte, the signed
gate steps aside only in this mode, identity comes from the token alone, and
the channel of a ``chat_id`` is found among the student's own ledger
channels.  The default (``service_signature``) is unchanged.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import anyio
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.chat_access import (
    CHAT_BEARER_AUTHENTICATOR_STATE,
    ChatApiAuthSettings,
    ChatBearerAuthenticator,
    ChatBearerDenied,
    ChatBearerGateMiddleware,
    ChatBearerThrottled,
    ChatBearerUnavailable,
    resolve_chat_access,
)
from scr.integrations.chat_bearer_composition import (
    FrappeBearerChatAuthenticator,
    chat_bearer_verifier,
    install_chat_bearer_authenticator,
)
from scr.integrations.frappe_rest.oauth import TokenIntrospection
from scr.integrations.service_auth import CHAT_BEARER_AUTH_STATE, SignedServiceAuthMiddleware
from scr.shared.mobile_channel import mobile_channel_id
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission, RetirementHttpBarrierMiddleware

SITE = "college.test"
USER = "student@example.invalid"
CHANNEL = "student@example.invalid _ assistant@example.invalid"
NAMESPACE = UUID("8b3c4bd0-3c8e-4b8a-9a77-3d2a1f9d0b11")
SECRET = "c" * 40


def _chat_id(channel: str) -> UUID:
    return uuid5(NAMESPACE, channel)


def _verifier(logged_user, *, cache_seconds: int = 0, per_minute: int = 20):
    """The real check over a fake Frappe: a valid introspection, then ``logged_user``."""

    import time as _time

    class Authority:
        def introspect_token(self, token):
            return TokenIntrospection(active=True, client_id="eye_college_mobile", exp=int(_time.time()) + 3600)

        def get_logged_user(self, token):
            return logged_user(token)

    return chat_bearer_verifier(
        Authority(), ChatApiAuthSettings(token_cache_seconds=cache_seconds),
        AssistantMobileSettings(failed_auth_per_minute=per_minute),
    )


class _RecordingBarrier:
    def __init__(self): self.calls, self.closed = [], 0
    def acquire_worker(self, *, site, owner_user_id, identity_epoch):
        self.calls.append((site, owner_user_id, identity_epoch))
        return SimpleNamespace(close=self.close)
    def close(self): self.closed += 1


class _Authenticator:
    def __init__(self, *, owner: str | Exception = USER, channel: str | None = CHANNEL, client_ip_header: str = "") -> None:
        self.owner, self.channel, self.tokens = owner, channel, []
        self.client_ip_header = client_ip_header
        self.addresses: list[str] = []

    async def owner_for_token(self, token: str, *, client_ip: str) -> str:
        self.tokens.append(token)
        self.addresses.append(client_ip)
        if isinstance(self.owner, Exception):
            raise self.owner
        return self.owner

    async def principal_for_token(self, token: str, *, client_ip: str):
        owner = await self.owner_for_token(token, client_ip=client_ip)
        return SimpleNamespace(sub=owner, identity_epoch='a' * 64)

    async def channel_for_chat(self, *, owner_user_id, site, chat_id, chat_id_for_channel):
        if self.channel is not None and chat_id_for_channel(self.channel) == chat_id:
            return self.channel
        return None


def _app_state(*, bearer: bool, authenticator=None) -> SimpleNamespace:
    adapter = SimpleNamespace(site=SITE, chat_id_for_channel=_chat_id)
    return SimpleNamespace(**{
        CHAT_BEARER_AUTH_STATE: bearer,
        CHAT_BEARER_AUTHENTICATOR_STATE: authenticator,
        "raven_chat_settings": SimpleNamespace(site=SITE, cursor_secret=SECRET, service_token=None),
        "retirement_http_configured": True,
        "retirement_http_barrier": _RecordingBarrier(),
        "retirement_http_admission": RetirementHttpAdmission(),
        "chat_service": SimpleNamespace(_adapter=adapter),
        "raven_chat_session_factory": lambda: None,
    })


def _call(middleware_class, state, *, path="/v1/chats/x", headers=None, client=None, **kwargs):
    reached: list[dict] = []
    reads = 0

    async def inner(scope, receive, send):
        reached.append(dict(scope.get("state", {})))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"{}", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    app = SimpleNamespace(state=state)
    scope = {
        "type": "http", "method": "GET", "path": path, "query_string": b"", "app": app,
        "headers": [(name.encode(), value.encode()) for name, value in (headers or {}).items()],
    }
    if client is not None:
        scope["client"] = client
    anyio.run(RetirementHttpBarrierMiddleware(middleware_class(inner, **kwargs)), scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return start["status"], json.loads(body), reached, reads


def test_the_default_mode_is_the_signature_and_the_gate_is_a_no_op() -> None:
    assert ChatApiAuthSettings.from_environment({}) == ChatApiAuthSettings()
    assert ChatApiAuthSettings().bearer is False
    status, _, reached, _ = _call(ChatBearerGateMiddleware, _app_state(bearer=False))
    assert status == 200 and reached == [{}]
    with pytest.raises(RuntimeError, match="CHAT_API_AUTH_MODE"):
        ChatApiAuthSettings.from_environment({"CHAT_API_AUTH_MODE": "cookie"})
    with pytest.raises(RuntimeError, match="CHAT_API_BEARER_MAX_CHANNELS"):
        ChatApiAuthSettings.from_environment({"CHAT_API_BEARER_MAX_CHANNELS": "0"})


@pytest.mark.parametrize("headers", [
    {}, {"authorization": "Basic abc"}, {"authorization": "Bearer "},
    {"authorization": "Bearer t", "signature": "sig"}, {"authorization": "Bearer t", "x-chat-owner": USER},
    {"authorization": "Bearer t", "x-raven-channel": CHANNEL},
])
def test_no_usable_token_or_any_claim_header_is_401_before_the_body(headers) -> None:
    authenticator = _Authenticator()
    status, body, reached, reads = _call(
        ChatBearerGateMiddleware, _app_state(bearer=True, authenticator=authenticator), headers=headers,
    )
    assert (status, body["error"], reached, reads, authenticator.tokens) == (401, "unauthorized", [], 0, [])


def test_a_refused_token_is_401_an_outage_503_and_no_authenticator_503() -> None:
    for owner, expected in ((ChatBearerDenied("no"), 401), (ChatBearerUnavailable("down"), 503), (ChatBearerThrottled("x"), 429)):
        status, _, reached, _ = _call(
            ChatBearerGateMiddleware, _app_state(bearer=True, authenticator=_Authenticator(owner=owner)),
            headers={"authorization": "Bearer token-1"},
        )
        assert (status, reached) == (expected, [])
    status, body, _, _ = _call(ChatBearerGateMiddleware, _app_state(bearer=True), headers={"authorization": "Bearer t"})
    assert (status, body["detail"]) == (503, "chat_not_configured")


def test_a_valid_token_reaches_the_route_with_the_owner_from_the_token_only() -> None:
    authenticator = _Authenticator()
    state = _app_state(bearer=True, authenticator=authenticator)
    status, _, reached, _ = _call(
        ChatBearerGateMiddleware, state, headers={"authorization": "Bearer token-1"},
    )
    assert status == 200 and reached == [{"chat_bearer_owner": USER, "retirement_identity_epoch": "a" * 64}] and authenticator.tokens == ["token-1"]
    assert state.retirement_http_barrier.calls == [(SITE, USER, "a" * 64)]
    assert state.retirement_http_barrier.closed == 1
    assert isinstance(authenticator, ChatBearerAuthenticator)


def test_the_signed_gate_steps_aside_for_chats_only_in_bearer_mode() -> None:
    state = _app_state(bearer=True, authenticator=_Authenticator())
    status, _, reached, _ = _call(SignedServiceAuthMiddleware, state, maximum_bytes=1024)
    assert status == 200 and reached
    status, _, reached, _ = _call(SignedServiceAuthMiddleware, _app_state(bearer=False), maximum_bytes=1024)
    assert status in {401, 503} and reached == []
    # Every other S2S family stays gated in bearer mode.
    status, _, reached, _ = _call(SignedServiceAuthMiddleware, state, path="/v1/data/x", maximum_bytes=1024)
    assert reached == []


def _request(state, owner: str | None):
    return SimpleNamespace(app=SimpleNamespace(state=state), state=SimpleNamespace(chat_bearer_owner=owner),
                           headers={}, method="GET")


def test_the_chat_resolves_to_the_students_own_channel() -> None:
    state = _app_state(bearer=True, authenticator=_Authenticator())
    access = anyio.run(lambda: resolve_chat_access(_request(state, USER), _chat_id(CHANNEL), state_changing=False))
    assert (access.owner.user_id, access.channel_id, access.site, access.owner_kind) == (USER, CHANNEL, SITE, "raven")
    assert access.cursor_secret == SECRET.encode()
    for chat_id in (uuid4(), _chat_id("someone else _ assistant")):
        with pytest.raises(HTTPException) as refused:
            anyio.run(lambda chat_id=chat_id: resolve_chat_access(_request(state, USER), chat_id, state_changing=False))
        assert refused.value.status_code == 404
    with pytest.raises(HTTPException) as refused:
        anyio.run(lambda: resolve_chat_access(_request(state, None), _chat_id(CHANNEL), state_changing=False))
    assert refused.value.status_code == 401


def _sessions():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    RagChatJob.__table__.create(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _job(sessions, *, owner: str, channel: str, site: str = SITE) -> None:
    with sessions() as session, session.begin():
        session.add(RagChatJob(
            id=uuid4(), job_key=uuid4().hex, kind="answer", owner_user_id=owner, site=site, channel_id=channel,
            question_message_id=uuid4().hex, source_revision=0, question="q", question_digest="a" * 64,
            state="delivered", accepted_at=datetime(2026, 10, 29, tzinfo=UTC).replace(tzinfo=None),
        ))


def test_the_authenticator_finds_only_the_owners_raven_channels() -> None:
    sessions = _sessions()
    _job(sessions, owner=USER, channel=CHANNEL)
    _job(sessions, owner=USER, channel=mobile_channel_id(SITE, USER, "eye-anatomy"))
    _job(sessions, owner="other@example.invalid", channel="other _ assistant")
    _job(sessions, owner=USER, channel="elsewhere", site="other.site")
    authenticator = FrappeBearerChatAuthenticator(_verifier(lambda token: USER), sessions, max_channels=10)
    assert isinstance(authenticator, ChatBearerAuthenticator)
    assert anyio.run(lambda: authenticator.owner_for_token("token", client_ip="203.0.113.2")) == USER

    def find(chat_id):
        return anyio.run(lambda: authenticator.channel_for_chat(
            owner_user_id=USER, site=SITE, chat_id=chat_id, chat_id_for_channel=_chat_id))

    assert find(_chat_id(CHANNEL)) == CHANNEL
    assert find(_chat_id(mobile_channel_id(SITE, USER, "eye-anatomy"))) is None
    assert find(_chat_id("other _ assistant")) is None and find(_chat_id("elsewhere")) is None


def test_the_authenticator_maps_the_token_errors() -> None:
    from scr.integrations.frappe_rest.errors import FrappeAuthError, FrappeUnavailable

    for error, expected in ((FrappeAuthError("no", status=401), ChatBearerDenied), (FrappeUnavailable("x"), ChatBearerUnavailable)):
        def refuse(token, error=error):
            raise error
        authenticator = FrappeBearerChatAuthenticator(_verifier(refuse, per_minute=1), _sessions(), max_channels=1)
        with pytest.raises(expected):
            anyio.run(lambda: authenticator.owner_for_token("t", client_ip="203.0.113.3"))
        if expected is ChatBearerDenied:
            with pytest.raises(ChatBearerThrottled):
                anyio.run(lambda: authenticator.owner_for_token("u", client_ip="203.0.113.3"))


def test_the_chat_verifier_uses_the_chat_cache_window_and_the_mobile_bounds() -> None:
    verifier = chat_bearer_verifier(
        SimpleNamespace(), ChatApiAuthSettings(token_cache_seconds=45),
        AssistantMobileSettings(token_negative_cache_seconds=9, allowed_client_ids=("x_app",), failed_auth_per_minute=3),
    )
    assert (verifier._policy.cache_seconds, verifier._policy.negative_cache_seconds) == (45, 9)
    assert (verifier._policy.allowed_client_ids, verifier._policy.channel, verifier._limiter._limit) == (
        frozenset({"x_app"}), "web", 3,
    )
    assert ChatApiAuthSettings().token_cache_seconds == 300


@pytest.mark.parametrize(("setting", "headers", "client", "expected"), [
    ("", {"x-real-ip": "198.51.100.4"}, ("10.0.0.5", 1), "10.0.0.5"),
    ("x-real-ip", {"x-real-ip": "198.51.100.4"}, ("10.0.0.5", 1), "198.51.100.4"),
    ("x-forwarded-for", {"x-forwarded-for": "1.2.3.4, 198.51.100.9"}, ("10.0.0.5", 1), "198.51.100.9"),
    ("x-real-ip", {}, None, "unknown"),
])
def test_the_gate_passes_the_client_address(setting, headers, client, expected) -> None:
    authenticator = _Authenticator(client_ip_header=setting)
    state = _app_state(bearer=True, authenticator=authenticator)
    _call(ChatBearerGateMiddleware, state, headers={"authorization": "Bearer token-1", **headers}, client=client)
    assert authenticator.addresses == [expected]


def test_bearer_mode_refuses_to_start_outside_the_rest_integration(monkeypatch) -> None:
    import scr.integrations.chat_bearer_composition as composition

    app = SimpleNamespace(state=SimpleNamespace(raven_chat_session_factory=lambda: None))
    install_chat_bearer_authenticator(app, ChatApiAuthSettings())
    assert getattr(app.state, CHAT_BEARER_AUTHENTICATOR_STATE) is None
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: SimpleNamespace(mode="legacy_bridge"))
    with pytest.raises(RuntimeError, match="RAVEN_INTEGRATION_MODE=rest"):
        install_chat_bearer_authenticator(app, ChatApiAuthSettings(mode="frappe_bearer"))
    rest = SimpleNamespace(mode="rest", rest_client=lambda: SimpleNamespace())
    monkeypatch.setattr(composition, "raven_integration_for", lambda _app: rest)
    install_chat_bearer_authenticator(app, ChatApiAuthSettings(mode="frappe_bearer"))
    assert isinstance(getattr(app.state, CHAT_BEARER_AUTHENTICATOR_STATE), FrappeBearerChatAuthenticator)


def test_the_app_reads_the_mode_once_and_keeps_the_default_openapi(monkeypatch) -> None:
    from scr.main import create_app

    monkeypatch.delenv("CHAT_API_AUTH_MODE", raising=False)
    default = create_app()
    assert getattr(default.state, CHAT_BEARER_AUTH_STATE) is False
    monkeypatch.setenv("CHAT_API_AUTH_MODE", "frappe_bearer")
    bearer = create_app()
    assert getattr(bearer.state, CHAT_BEARER_AUTH_STATE) is True
    assert set(bearer.openapi()["paths"]) == set(default.openapi()["paths"])
