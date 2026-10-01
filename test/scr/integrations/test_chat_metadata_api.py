from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import scr.integrations.chat_metadata_api as metadata_api
import scr.DB.crud.native_analytics as native_analytics
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.integrations.chat_access import ResolvedChatAccess
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)
from scr.stores.access.backend_client import StudentAccessContext


def test_unsigned_bridge_feedback_is_rejected_before_the_route_can_open_a_repository(monkeypatch) -> None:
    """A browser cannot turn bridge headers into a database write capability."""

    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080",
        keys=(ServiceKey(key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"m" * 32),),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = object()
    app.state.raven_chat_settings = type("Settings", (), {"site": "raven.localhost", "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    metadata_api.install_chat_metadata_routes(app)

    async def forbidden_resolver(*args, **kwargs):
        raise AssertionError("metadata route reached before service authentication")

    monkeypatch.setattr(metadata_api, "resolve_chat_access", forbidden_resolver)
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        response = client.patch(
            f"/v1/chats/{uuid4()}/messages/native-answer/feedback",
            json={"feedback": "like"},
            headers={"X-Chat-Owner": "student-a", "X-Raven-Channel": "channel-a"},
        )
    assert response.status_code == 401


def test_signed_native_event_and_feedback_use_only_resolver_proven_references(monkeypatch) -> None:
    """The route body cannot supply a native owner, source, or database key."""

    chat_id = uuid4()
    key = ServiceKey(key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"m" * 32)
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    class _Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = type("Settings", (), {"site": "raven.localhost", "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    metadata_api.install_chat_metadata_routes(app)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: _Session(), cursor_secret=b"c" * 32,
    )
    writes: list[str] = []

    async def _resolve(request, chat_id, *, state_changing):
        if request.state.raven_service_auth_principal.owner_user_id != "student-a":
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="not_found")
        return access

    class _Native:
        def conversation_reference(self, *, access, channel_id):
            return type("Conversation", (), {"owner_user_id": "student-a", "site": "raven.localhost", "conversation_channel_id": "channel-a"})()

        def resolve_message(self, *, access, channel_id, message_id, expected_role):
            assert expected_role == "assistant"
            return type("Source", (), {"owner_user_id": "student-a", "site": "raven.localhost", "conversation_channel_id": "channel-a", "message_id": message_id})()

    class _Repository:
        def __init__(self, session):
            pass

        def record_event(self, *, reference, payload):
            assert reference.owner_user_id == "student-a"
            writes.append("event")
            return "recorded", uuid4()

        def set_feedback(self, *, source, payload):
            assert source.message_id == "assistant-source"
            writes.append("feedback")

    monkeypatch.setattr(metadata_api, "resolve_chat_access", _resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _Native())
    monkeypatch.setattr(native_analytics, "NativeAnalyticsRepository", _Repository)
    event_body = ('{"event_id":"%s","ui_session_id":"%s","event_type":"open"}' % (uuid4(), uuid4())).encode()
    feedback_body = b'{"feedback":"like"}'

    def headers(*, path: str, body: bytes, owner: str, nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(method="POST" if path.endswith("events") else "PATCH", scheme="http", authority="rag-chat-api:8080", path=path, query="", headers={"content-type": "application/json"}, body=body),
            key=key, owner_user_id=owner, channel_id="channel-a", nonce=nonce,
        )

    event_path = f"/v1/chats/{chat_id}/events"
    feedback_path = f"/v1/chats/{chat_id}/messages/assistant-source/feedback"
    invalid_feedback_body = b'{"feedback":"invalid"}'
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        event = client.post(event_path, content=event_body, headers=headers(path=event_path, body=event_body, owner="student-a", nonce="e" * 24))
        feedback = client.patch(feedback_path, content=feedback_body, headers=headers(path=feedback_path, body=feedback_body, owner="student-a", nonce="f" * 24))
        cross_owner = client.patch(feedback_path, content=feedback_body, headers=headers(path=feedback_path, body=feedback_body, owner="student-b", nonce="x" * 24))
        invalid_feedback = client.patch(feedback_path, content=invalid_feedback_body, headers=headers(path=feedback_path, body=invalid_feedback_body, owner="student-a", nonce="i" * 24))
    assert event.status_code == 200
    assert event.json() == {"status": "recorded"}
    assert feedback.status_code == 200
    assert feedback.json() == {"status": "updated"}
    assert cross_owner.status_code == 404
    assert invalid_feedback.status_code == 422
    assert writes == ["event", "feedback"]


class _Transaction:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def begin(self):
        return _Transaction()


def test_signed_native_feedback_denial_is_404_while_missing_reader_is_503(monkeypatch) -> None:
    """A verified-source ACL failure must never escape as a 500 response."""

    chat_id = uuid4()
    key = ServiceKey(
        key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA,
        site="raven.localhost", secret=b"m" * 32,
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    class _Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = type("Settings", (), {"site": "raven.localhost", "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    metadata_api.install_chat_metadata_routes(app)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: _Session(), cursor_secret=b"c" * 32,
    )

    async def resolve(request, resolved_chat_id, *, state_changing):
        assert resolved_chat_id == chat_id
        return access

    class _DeniedNative:
        def resolve_message(self, **kwargs):
            raise RavenNativeSourceDenied("assistant source is outside the owner scope")

    monkeypatch.setattr(metadata_api, "resolve_chat_access", resolve)
    body = b'{"feedback":"like"}'
    path = f"/v1/chats/{chat_id}/messages/denied-answer/feedback"

    def signed(nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(
                method="PATCH", scheme="http", authority="rag-chat-api:8080", path=path,
                query="", headers={"content-type": "application/json"}, body=body,
            ),
            key=key, owner_user_id="student-a", channel_id="channel-a", nonce=nonce,
        )

    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _DeniedNative())
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        denied = client.patch(path, content=body, headers=signed("d" * 24))
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: (_ for _ in ()).throw(RuntimeError("not configured")))
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        unavailable = client.patch(path, content=body, headers=signed("u" * 24))

    assert (denied.status_code, denied.json()) == (404, {"detail": "not_found"})
    assert (unavailable.status_code, unavailable.json()) == (503, {"detail": "native_read_not_configured"})

    class _UnavailableNative(_DeniedNative):
        def resolve_message(self, **kwargs):
            raise RavenNativeSourceUnavailable("bridge evidence temporarily unavailable", retry_after_seconds=7)

    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _UnavailableNative())
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        source_unavailable = client.patch(path, content=body, headers=signed("s" * 24))
    assert source_unavailable.status_code == 503
    assert source_unavailable.json() == {"detail": "native_source_unavailable"}
    assert source_unavailable.headers["retry-after"] == "7"


def test_native_metadata_write_cancellation_is_logged_as_cancelled_not_success(monkeypatch) -> None:
    """An interrupted event write cannot emit a successful terminal stage."""

    import asyncio
    from types import SimpleNamespace

    from scr.integrations.api_contracts import ChatEventPayload

    chat_id = uuid4()
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: _Session(), cursor_secret=b"c" * 32,
    )
    terminal: list[str] = []

    class _Timer:
        @classmethod
        def begin(cls, stage, **kwargs):
            assert stage == "metadata_event"
            return cls()

        def end(self, *, outcome="success", **kwargs):
            terminal.append(outcome)

        def fail(self, error, **kwargs):
            terminal.append("failure")

    async def resolve(*args, **kwargs):
        return access

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(metadata_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: None)
    monkeypatch.setattr(metadata_api, "SafeStageTimer", _Timer)
    monkeypatch.setattr(metadata_api.anyio.to_thread, "run_sync", cancelled)
    request = SimpleNamespace(state=SimpleNamespace(request_id="trace_12345678"))
    payload = ChatEventPayload(event_id=uuid4(), ui_session_id=uuid4(), event_type="open")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(metadata_api.record_chat_event(chat_id, payload, request))
    assert terminal == ["cancelled"]


@pytest.mark.non_rag_mariadb
def test_signed_native_metadata_routes_commit_deduplicate_feedback_clear_and_owner_deny(
    monkeypatch,
    migrated_native_schema,
) -> None:
    """Signed native routes use real event/feedback writers and no UUID projection."""

    from datetime import UTC, datetime
    from hashlib import sha256
    import json

    import scr.observability as observability
    from sqlalchemy import func, select
    from sqlalchemy.orm import sessionmaker

    from scr.DB.models import ChatEvent, MessageFeedback, RagChatJob
    from scr.integrations.raven_native_source import VerifiedRavenSource

    chat_id = uuid4()
    owner_id = "synthetic.student@example.invalid"
    other_id = "synthetic.reviewer@example.invalid"
    channel_id = f"thread-{uuid4().hex}"
    question_id = f"question-{uuid4().hex}"
    answer_id = f"answer-{uuid4().hex}"
    question = "Synthetic native question"
    answer = "Synthetic native answer"
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory() as session:
        session.add(RagChatJob(
            id=uuid4(), job_key=uuid4().hex * 2, kind="answer", owner_user_id=owner_id,
            site="synthetic.test", channel_id=channel_id, question_message_id=question_id,
            source_revision=1, question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=answer_id, answer_content=answer,
            answer_content_digest=sha256(answer.encode()).hexdigest(), state="delivered",
            completed_at=datetime.now(UTC),
        ))
        session.commit()

    key = ServiceKey(
        key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA,
        site="synthetic.test", secret=b"m" * 32,
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    class _Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = type("Settings", (), {"site": "synthetic.test", "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    metadata_api.install_chat_metadata_routes(app)

    def access_for(owner_id: str) -> ResolvedChatAccess:
        return ResolvedChatAccess(
            chat_id=chat_id,
            owner=StudentAccessContext(user_id=owner_id, role="student", course_offering_ids=()),
            owner_kind="raven", site="synthetic.test", channel_id=channel_id,
            session_factory=factory, cursor_secret=b"c" * 32,
        )

    async def resolve(request, resolved_chat_id, *, state_changing):
        assert resolved_chat_id == chat_id
        return access_for(request.state.raven_service_auth_principal.owner_user_id)

    class _Native:
        site = "synthetic.test"

        def conversation_reference(self, *, access, channel_id):
            return type("Conversation", (), {
                "owner_user_id": access.user_id, "site": self.site,
                "conversation_channel_id": channel_id,
            })()

        def resolve_message(self, *, access, channel_id, message_id, expected_role):
            assert expected_role == "assistant"
            if access.user_id != owner_id or message_id != answer_id:
                raise RavenNativeSourceDenied("assistant source outside owner scope")
            now = datetime.now(UTC)
            return VerifiedRavenSource(
                owner_user_id=owner_id, assigned_bot_id="synthetic-bot", site=self.site,
                conversation_channel_id=channel_id, message_channel_id=channel_id,
                source_title=None, channel_created_at=now, channel_last_activity_at=now,
                last_activity_is_creation_fallback=False, message_id=answer_id, content=answer,
                message_created_at=now, role="assistant", source_key=sha256(answer_id.encode()).hexdigest(),
                source_revision=1,
            )

    monkeypatch.setattr(metadata_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _Native())
    emitted: list[dict[str, object]] = []
    capture = lambda template, encoded: emitted.append(json.loads(encoded)) if template == "rag_metric %s" else None
    monkeypatch.setattr(observability.logger, "info", capture)
    monkeypatch.setattr(observability.logger, "error", capture)
    event_path = f"/v1/chats/{chat_id}/events"
    feedback_path = f"/v1/chats/{chat_id}/messages/{answer_id}/feedback"
    event_id, session_id = uuid4(), uuid4()
    event_body = (f'{{"event_id":"{event_id}","ui_session_id":"{session_id}","event_type":"focus"}}').encode()
    feedback_body = b'{"feedback":"like","reason_code":"accurate","detail":"Synthetic detail"}'
    clear_body = b'{"feedback":null}'

    def signed(*, method: str, path: str, body: bytes, owner: str, nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(
                method=method, scheme="http", authority="rag-chat-api:8080", path=path,
                query="", headers={"content-type": "application/json"} if body else {}, body=body,
            ),
            key=key, owner_user_id=owner, channel_id=channel_id, nonce=nonce,
        )

    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        event = client.post(event_path, content=event_body, headers=signed(method="POST", path=event_path, body=event_body, owner=owner_id, nonce="a" * 24))
        replay = client.post(event_path, content=event_body, headers=signed(method="POST", path=event_path, body=event_body, owner=owner_id, nonce="b" * 24))
        feedback = client.patch(feedback_path, content=feedback_body, headers=signed(method="PATCH", path=feedback_path, body=feedback_body, owner=owner_id, nonce="c" * 24))
        denied = client.patch(feedback_path, content=feedback_body, headers=signed(method="PATCH", path=feedback_path, body=feedback_body, owner=other_id, nonce="d" * 24))
        cleared = client.patch(feedback_path, content=clear_body, headers=signed(method="PATCH", path=feedback_path, body=clear_body, owner=owner_id, nonce="e" * 24))

    assert event.json() == {"status": "recorded"}
    assert replay.json() == {"status": "deduplicated"}
    assert feedback.json() == cleared.json() == {"status": "updated"}
    assert denied.status_code == 404
    with factory() as session:
        event = session.get(ChatEvent, event_id)
        assert event is not None
        assert (event.chat_id, event.raven_owner_user_id, event.raven_site, event.raven_channel_id, event.ui_session_id, event.event_type) == (
            None, owner_id, "synthetic.test", channel_id, session_id, "focus"
        )
        assert session.scalar(select(func.count()).select_from(ChatEvent)) == 1
        assert session.scalar(select(func.count()).select_from(MessageFeedback)) == 0
    assert sum(item["event"] == "stage_end" and item["stage"] == "metadata_event" for item in emitted) == 2
    assert sum(item["event"] == "stage_end" and item["stage"] == "metadata_feedback" for item in emitted) == 2
    assert any(
        item["event"] == "stage_failure"
        and item["stage"] == "metadata_feedback"
        and item["error_type"] == "RavenNativeSourceDenied"
        for item in emitted
    )
    assert answer not in json.dumps(emitted)
