from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import scr.integrations.chat_metadata_api as metadata_api
import scr.DB.crud.conversation_activity as conversation_activity
from scr.DB.crud.answer_read_model import AnswerReadModel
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
    metadata_api.install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)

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
    metadata_api.install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)
    epoch = "a" * 64
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=(), identity_epoch=epoch),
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

        def record_event(self, *, reference, payload, ledger, identity_epoch):
            assert identity_epoch == epoch
            assert reference.owner_user_id == "student-a"
            assert isinstance(ledger, conversation_activity.NativeConversationEventLedger)
            writes.append("event")
            return "recorded", uuid4()

        def set_feedback(self, *, source, payload, delivered_answers):
            assert isinstance(delivered_answers, AnswerReadModel)
            assert source.message_id == "assistant-source"
            writes.append("feedback")

    monkeypatch.setattr(metadata_api, "resolve_chat_access", _resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _Native())
    monkeypatch.setattr(metadata_api, "NativeConversationActivityRepository", _Repository)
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
    metadata_api.install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)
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
    request = SimpleNamespace(
        state=SimpleNamespace(request_id="trace_12345678"),
        app=SimpleNamespace(state=SimpleNamespace(
            chat_metadata_event_ledger=conversation_activity.NativeConversationEventLedger(),
        )),
    )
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

    from scr.DB.models import MessageFeedback, RagChatJob, UserMemoryFact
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
    metadata_api.install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)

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
        # ``chat_events`` was dropped in M8.2: the event leaves no row, but it
        # still created the conversation's one typed state row.
        assert session.scalar(
            select(func.count()).select_from(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.user_id == owner_id,
                UserMemoryFact.raven_channel_id == channel_id,
            )
        ) == 1
        assert session.scalar(select(func.count()).select_from(MessageFeedback)) == 0
    event_stages = [item for item in emitted if item["event"] == "stage_end" and item["stage"] == "metadata_event"]
    # The event itself is the structured stage event, with its outcome.
    assert [item.get("status") for item in event_stages] == ["recorded", "deduplicated"]
    assert sum(item["event"] == "stage_end" and item["stage"] == "metadata_feedback" for item in emitted) == 2
    assert any(
        item["event"] == "stage_failure"
        and item["stage"] == "metadata_feedback"
        and item["error_type"] == "RavenNativeSourceDenied"
        for item in emitted
    )
    assert answer not in json.dumps(emitted)


# The event and feedback writers moved from ``analytics`` to ``conversation``
# (ق-ل, 2026-10-11).  This module is the one whose clock the event writer
# reads; the scripted run below pins every response the routes gave before the
# move (it passed unchanged against the pre-move writers), including the 409,
# 429 and 404 arms the test above does not reach.  Re-verified on MariaDB on
# 2026-10-11 against a scratch copy with the pre-move files overlaid, with only
# ``install_chat_metadata_routes(app)`` and the clock module adapted to the old
# API: ``.cache/deleted-archive-20261005/m2-analytics-finish-20261011/evidence/
# test_zz_before_equality.py``.
_EVENT_WRITER_MODULE = conversation_activity


@pytest.mark.non_rag_mariadb
def test_metadata_route_responses_are_unchanged_by_the_conversation_writer_move(
    monkeypatch,
    migrated_native_schema,
) -> None:
    from datetime import UTC, datetime
    from hashlib import sha256

    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker

    from scr.DB.models import MessageFeedback, RagChatJob, UserMemoryFact
    from scr.integrations.raven_native_source import VerifiedRavenSource

    frozen = datetime(2026, 3, 1, 10, 0, 7, tzinfo=UTC)
    monkeypatch.setattr(_EVENT_WRITER_MODULE, "utc_now", lambda: frozen)
    chat_id = uuid4()
    owner_id = "golden.metadata@example.invalid"
    channel_id = "golden-metadata-channel"
    site = "golden.test"
    answers = {
        # message id -> (job state, stored answer, content the reader returns)
        "answer-delivered": ("delivered", "Delivered answer", "Delivered answer"),
        "answer-undelivered": ("answered", "Pending answer", "Pending answer"),
        "answer-edited": ("delivered", "Original answer", "Edited answer"),
    }
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory() as session:
        for index, (message_id, (state, stored, _shown)) in enumerate(answers.items(), start=1):
            question = f"golden metadata question {index}"
            session.add(RagChatJob(
                id=uuid4(), job_key=sha256(f"golden-metadata-{index}".encode()).hexdigest(), kind="answer",
                owner_user_id=owner_id, site=site, channel_id=channel_id,
                question_message_id=f"question-{index}", source_revision=1, question=question,
                question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=message_id,
                answer_content=stored, answer_content_digest=sha256(stored.encode()).hexdigest(),
                state=state, completed_at=frozen,
            ))
        session.commit()

    key = ServiceKey(key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site=site, secret=b"m" * 32)
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    class _Replay:
        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            return True

    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = type("Settings", (), {"site": site, "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    metadata_api.install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id=owner_id, role="student", course_offering_ids=()),
        owner_kind="raven", site=site, channel_id=channel_id,
        session_factory=factory, cursor_secret=b"c" * 32,
    )

    async def resolve(request, resolved_chat_id, *, state_changing):
        return access

    class _Native:
        def conversation_reference(self, *, access, channel_id):
            return type("Conversation", (), {
                "owner_user_id": access.user_id, "site": site, "conversation_channel_id": channel_id,
            })()

        def resolve_message(self, *, access, channel_id, message_id, expected_role):
            shown = answers[message_id][2]
            return VerifiedRavenSource(
                owner_user_id=owner_id, assigned_bot_id="golden-bot", site=site,
                conversation_channel_id=channel_id, message_channel_id=channel_id,
                source_title=None, channel_created_at=frozen, channel_last_activity_at=frozen,
                last_activity_is_creation_fallback=False, message_id=message_id, content=shown,
                message_created_at=frozen, role="assistant", source_key=sha256(message_id.encode()).hexdigest(),
                source_revision=1,
            )

    monkeypatch.setattr(metadata_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: _Native())
    nonces = iter(f"{index:024d}" for index in range(1, 100))

    def call(client, method: str, path: str, body: bytes):
        headers = sign_http_request(
            ServiceAuthRequest(
                method=method, scheme="http", authority="rag-chat-api:8080", path=path, query="",
                headers={"content-type": "application/json"}, body=body,
            ),
            key=key, owner_user_id=owner_id, channel_id=channel_id, nonce=next(nonces),
        )
        response = client.request(method, path, content=body, headers=headers)
        return (response.status_code, response.json(), response.headers.get("retry-after"))

    def event(event_id, session_id, event_type: str) -> bytes:
        return f'{{"event_id":"{event_id}","ui_session_id":"{session_id}","event_type":"{event_type}"}}'.encode()

    event_path = f"/v1/chats/{chat_id}/events"
    sessions = [uuid4() for _ in range(9)]
    first_event = uuid4()
    results = []
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        results.append(call(client, "POST", event_path, event(first_event, sessions[0], "focus")))
        results.append(call(client, "POST", event_path, event(first_event, sessions[0], "focus")))
        # The same event ID cannot be replayed with different immutable data.
        results.append(call(client, "POST", event_path, event(first_event, sessions[0], "blur")))
        # A fresh ID for the same session/type/bucket is the same allowance.
        results.append(call(client, "POST", event_path, event(uuid4(), sessions[0], "focus")))
        # Seven more sessions fill the eight-event bucket; the ninth is refused.
        for session_id in sessions[1:8]:
            results.append(call(client, "POST", event_path, event(uuid4(), session_id, "open")))
        results.append(call(client, "POST", event_path, event(uuid4(), sessions[8], "open")))
        results.append(call(client, "POST", event_path, event(uuid4(), sessions[8], "nonsense")))
        for message_id, body in (
            ("answer-delivered", b'{"feedback":"like","reason_code":"accurate","detail":"Golden detail"}'),
            ("answer-delivered", b'{"feedback":"dislike","reason_code":"incorrect","suggested_answer":"Golden fix"}'),
            ("answer-undelivered", b'{"feedback":"like"}'),
            ("answer-edited", b'{"feedback":"like"}'),
            ("answer-delivered", b'{"feedback":"invalid"}'),
            ("answer-undelivered", b'{"feedback":null}'),
        ):
            results.append(call(client, "PATCH", f"/v1/chats/{chat_id}/messages/{message_id}/feedback", body))
    with factory() as session:
        states = list(session.scalars(select(UserMemoryFact).where(UserMemoryFact.record_type == "conversation_state")))
        stored_feedback = [
            (row.raven_message_id, row.feedback, row.reason_code, row.detail, row.suggested_answer)
            for row in session.scalars(select(MessageFeedback))
        ]

    session_index = {str(value): index for index, value in enumerate(sessions)}
    assert results == [
        (200, {"status": "recorded"}, None),
        (200, {"status": "deduplicated"}, None),
        (409, {"detail": "native_event_conflict"}, None),
        (200, {"status": "deduplicated"}, None),
        *[(200, {"status": "recorded"}, None)] * 7,
        (429, {"detail": "event_rate_limited"}, "15"),
        (422, results[12][1], None),
        (200, {"status": "updated"}, None),
        (200, {"status": "updated"}, None),
        (404, {"detail": "not_found"}, None),
        (404, {"detail": "not_found"}, None),
        (422, results[17][1], None),
        (404, {"detail": "not_found"}, None),
    ]
    # Pydantic rejects the invalid payloads before any writer runs.
    assert {item["loc"][-1] for item in results[12][1]["detail"]} == {"event_type"}
    assert {item["loc"][-1] for item in results[17][1]["detail"]} == {"feedback"}
    # M8.2: no event row is stored any more; the responses above are the
    # unchanged contract (kept by the process-local ledger), and the events
    # created exactly one conversation-state row.
    assert session_index and [(state.user_id, state.raven_channel_id) for state in states] == [(owner_id, channel_id)]
    assert stored_feedback == [("answer-delivered", "dislike", "incorrect", None, "Golden fix")]


def test_feedback_without_an_installed_delivered_answer_verifier_fails_closed_as_503(monkeypatch) -> None:
    """The composition root always installs ``answering``'s verifier; a missing one is an outage."""

    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException

    from scr.integrations.api_contracts import MessageFeedbackPayload

    chat_id = uuid4()
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: pytest.fail("no session may open without the verifier"), cursor_secret=b"c" * 32,
    )

    async def resolve(*args, **kwargs):
        return access

    monkeypatch.setattr(metadata_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(metadata_api, "configured_native_read_facade", lambda request, access: object())
    for installed in (None, "not-callable"):
        request = SimpleNamespace(
            state=SimpleNamespace(request_id="trace_12345678"),
            app=SimpleNamespace(state=SimpleNamespace(chat_metadata_delivered_answers=installed)),
        )
        with pytest.raises(HTTPException) as refused:
            asyncio.run(metadata_api.set_chat_message_feedback(
                chat_id, "answer-a", MessageFeedbackPayload(feedback="like"), request,
            ))
        assert (refused.value.status_code, refused.value.detail) == (503, "native_read_not_configured")


def test_a_committed_open_hands_only_identifiers_to_the_wake_hook_and_never_fails_the_route() -> None:
    """Wake-on-open (first-question fixes, 2026-10-11).

    The hook receives the three identifiers the event already committed and
    nothing else; a missing hook is a no-op, and a failing hook cannot turn
    the recorded event into an error.
    """

    from types import SimpleNamespace

    from scr.DB.schemas.raven_provenance import RavenConversationRef
    from scr.integrations.chat_metadata_api import _notify_conversation_opened

    reference = RavenConversationRef(owner_user_id="student-a", site="raven.localhost", channel_id="thread-a")
    seen: list[dict] = []
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(chat_conversation_opened=lambda **kw: seen.append(kw))))
    _notify_conversation_opened(request, reference)
    assert seen == [{"owner_user_id": "student-a", "site": "raven.localhost", "channel_id": "thread-a"}]

    _notify_conversation_opened(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())), reference)

    def broken(**_kwargs):
        raise RuntimeError("wake failed")

    _notify_conversation_opened(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(chat_conversation_opened=broken))), reference)
