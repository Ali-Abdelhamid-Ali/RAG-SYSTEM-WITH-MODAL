from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import scr.integrations.chat_memory_api as memory_api
import scr.DB.crud.memory as memory_crud
from scr.integrations.chat_access import ResolvedChatAccess
from scr.integrations.raven_native_source import RavenNativeSourceDenied, RavenNativeSourceUnavailable
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)
from scr.stores.access.backend_client import StudentAccessContext


def test_unsigned_bridge_memory_approval_is_rejected_before_source_or_database_access(monkeypatch) -> None:
    """Native source text is never resolved for an unauthenticated bridge body."""

    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080",
        keys=(ServiceKey(key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"m" * 32),),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = object()
    app.state.raven_chat_settings = type("Settings", (), {"site": "raven.localhost", "service_token": "x" * 32})()
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    memory_api.install_chat_memory_routes(app)

    async def forbidden_resolver(*args, **kwargs):
        raise AssertionError("memory route reached before service authentication")

    monkeypatch.setattr(memory_api, "resolve_chat_access", forbidden_resolver)
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        response = client.post(
            f"/v1/chats/{uuid4()}/memory/facts",
            json={"source": "native", "native_source_message_id": "student-source", "kind": "preference"},
            headers={"X-Chat-Owner": "student-a", "X-Raven-Channel": "channel-a"},
        )
    assert response.status_code == 401


def test_signed_native_memory_approval_derives_fact_content_from_the_verified_source(monkeypatch) -> None:
    """A signed payload names a source; it never writes caller-supplied fact text."""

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
    memory_api.install_chat_memory_routes(app)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: _Session(), cursor_secret=b"c" * 32,
    )
    saved: list[tuple[str, str]] = []

    async def _resolve(request, chat_id, *, state_changing):
        if request.state.raven_service_auth_principal.owner_user_id != "student-a":
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="not_found")
        return access

    class _Native:
        site = "raven.localhost"

        def conversation_reference(self, *, access, channel_id):
            return type("Conversation", (), {"owner_user_id": "student-a", "site": self.site, "conversation_channel_id": "channel-a"})()

        def resolve_verified_message(self, *, access, channel_id, message_id, expected_role):
            assert message_id == "student-source"
            assert expected_role == "user"
            return type("Source", (), {"owner_user_id": "student-a", "site": self.site, "conversation_channel_id": "channel-a", "message_id": message_id, "content": "I prefer concise explanations."})()

    class _Memory:
        def __init__(self, session):
            pass

        def add_native_approved_fact(self, *, access, fact_id, source, content, kind, expires_at):
            saved.append((content, kind))
            return type("Fact", (), {
                "id": fact_id, "source_chat_id": None, "source_message_id": None,
                "raven_site": "raven.localhost", "raven_channel_id": "channel-a",
                "raven_source_message_id": "student-source", "kind": kind, "content": content,
                "approved_at": datetime.now(UTC),
                "last_used_at": None, "expires_at": None,
            })()

    monkeypatch.setattr(memory_api, "resolve_chat_access", _resolve)
    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: _Native())
    monkeypatch.setattr(memory_crud, "ChatMemoryRepository", _Memory)
    body = b'{"source":"native","native_source_message_id":"student-source","kind":"preference"}'
    path = f"/v1/chats/{chat_id}/memory/facts"

    def headers(*, body: bytes, owner: str, nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(method="POST", scheme="http", authority="rag-chat-api:8080", path=path, query="", headers={"content-type": "application/json"}, body=body),
            key=key, owner_user_id=owner, channel_id="channel-a", nonce=nonce,
        )

    invalid_body = b'{"source":"native","kind":"preference"}'
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        approved = client.post(path, content=body, headers=headers(body=body, owner="student-a", nonce="a" * 24))
        cross_owner = client.post(path, content=body, headers=headers(body=body, owner="student-b", nonce="b" * 24))
        invalid = client.post(path, content=invalid_body, headers=headers(body=invalid_body, owner="student-a", nonce="i" * 24))
    assert approved.status_code == 200
    assert approved.json()["content"] == "I prefer concise explanations."
    assert cross_owner.status_code == 404
    assert invalid.status_code == 422
    assert saved == [("I prefer concise explanations.", "preference")]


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


def test_signed_native_memory_denial_is_not_reported_as_an_internal_error(monkeypatch) -> None:
    """A resolver ACL denial is 404; a missing native runtime remains 503."""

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
    memory_api.install_chat_memory_routes(app)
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
        site = "raven.localhost"

        def conversation_reference(self, *, access, channel_id):
            return type("Conversation", (), {
                "owner_user_id": "student-a", "site": self.site,
                "conversation_channel_id": channel_id,
            })()

        def resolve_verified_message(self, **kwargs):
            raise RavenNativeSourceDenied("source is outside the owner scope")

    monkeypatch.setattr(memory_api, "resolve_chat_access", resolve)
    body = b'{"source":"native","native_source_message_id":"denied-source","kind":"preference"}'
    path = f"/v1/chats/{chat_id}/memory/facts"

    def signed(nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(
                method="POST", scheme="http", authority="rag-chat-api:8080", path=path,
                query="", headers={"content-type": "application/json"}, body=body,
            ),
            key=key, owner_user_id="student-a", channel_id="channel-a", nonce=nonce,
        )

    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: _DeniedNative())
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        denied = client.post(path, content=body, headers=signed("d" * 24))
    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: (_ for _ in ()).throw(RuntimeError("not configured")))
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        unavailable = client.post(path, content=body, headers=signed("u" * 24))

    assert (denied.status_code, denied.json()) == (404, {"detail": "not_found"})
    assert (unavailable.status_code, unavailable.json()) == (503, {"detail": "native_read_not_configured"})

    class _UnavailableNative(_DeniedNative):
        def resolve_verified_message(self, **kwargs):
            raise RavenNativeSourceUnavailable("bridge evidence temporarily unavailable", retry_after_seconds=7)

    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: _UnavailableNative())
    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        source_unavailable = client.post(path, content=body, headers=signed("s" * 24))
    assert source_unavailable.status_code == 503
    assert source_unavailable.json() == {"detail": "native_source_unavailable"}
    assert source_unavailable.headers["retry-after"] == "7"


def test_native_memory_write_cancellation_is_logged_as_cancelled_not_success(monkeypatch) -> None:
    """Cancellation ends the write stage without opening a database transaction."""

    import asyncio
    from types import SimpleNamespace

    from scr.integrations.api_contracts import MemoryFactCreatePayload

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
            assert stage == "memory_write"
            return cls()

        def end(self, *, outcome="success", **kwargs):
            terminal.append(outcome)

        def fail(self, error, **kwargs):
            terminal.append("failure")

    async def resolve(*args, **kwargs):
        return access

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(memory_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: None)
    monkeypatch.setattr(memory_api, "SafeStageTimer", _Timer)
    monkeypatch.setattr(memory_api.anyio.to_thread, "run_sync", cancelled)
    request = SimpleNamespace(state=SimpleNamespace(request_id="trace_12345678"))
    payload = MemoryFactCreatePayload(source="native", native_source_message_id="source", kind="preference")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(memory_api.approve_fact(chat_id, payload, request))
    assert terminal == ["cancelled"]


@pytest.mark.non_rag_mariadb
def test_signed_native_memory_routes_commit_list_expire_and_delete_against_disposable_mariadb(
    monkeypatch,
    migrated_native_schema,
) -> None:
    """Signed native memory endpoints use the real owner-scoped repository."""

    from datetime import UTC, datetime, timedelta
    import json

    import scr.observability as observability
    from sqlalchemy import func, select
    from sqlalchemy.orm import sessionmaker

    from scr.DB.models import UserMemoryFact

    chat_id = uuid4()
    owner_id = "synthetic.student@example.invalid"
    other_id = "synthetic.reviewer@example.invalid"
    channel_id = f"thread-{uuid4().hex}"
    expected_channel_id = channel_id
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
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
    memory_api.install_chat_memory_routes(app)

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

        def resolve_verified_message(self, *, access, channel_id, message_id, expected_role):
            assert expected_role == "user"
            if access.user_id != owner_id or channel_id != expected_channel_id:
                raise RavenNativeSourceDenied("source outside owner scope")
            return type("Source", (), {
                "owner_user_id": owner_id, "site": self.site,
                "conversation_channel_id": channel_id, "message_id": message_id,
                "content": "Synthetic student preference.",
            })()

    monkeypatch.setattr(memory_api, "resolve_chat_access", resolve)
    monkeypatch.setattr(memory_api, "configured_native_read_facade", lambda request, access: _Native())
    emitted: list[dict[str, object]] = []
    capture = lambda template, encoded: emitted.append(json.loads(encoded)) if template == "rag_metric %s" else None
    monkeypatch.setattr(observability.logger, "info", capture)
    monkeypatch.setattr(observability.logger, "error", capture)
    path = f"/v1/chats/{chat_id}/memory/facts"
    # The expiry is set at approval: ``PATCH .../memory/facts/{fact_id}`` (no
    # caller) was removed on 2026-10-11, so creation is the only live way to
    # give a fact an expiry, and it is asserted on the created fact below.
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    create_body = (
        '{"source":"native","native_source_message_id":"source-1","kind":"preference",'
        f'"expires_at":"{future}"}}'
    ).encode()

    def signed(*, method: str, path: str, body: bytes, owner: str, nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(
                method=method, scheme="http", authority="rag-chat-api:8080", path=path,
                query="", headers={"content-type": "application/json"} if body else {}, body=body,
            ),
            key=key, owner_user_id=owner, channel_id=channel_id, nonce=nonce,
        )

    with TestClient(app, base_url="http://rag-chat-api:8080", raise_server_exceptions=False) as client:
        created = client.post(path, content=create_body, headers=signed(method="POST", path=path, body=create_body, owner=owner_id, nonce="a" * 24))
        fact_id = created.json()["fact_id"]
        listed = client.get(path, headers=signed(method="GET", path=path, body=b"", owner=owner_id, nonce="b" * 24))
        rejected = client.post(path, content=create_body, headers=signed(method="POST", path=path, body=create_body, owner=other_id, nonce="d" * 24))
        deleted = client.delete(
            f"{path}/{fact_id}",
            headers=signed(method="DELETE", path=f"{path}/{fact_id}", body=b"", owner=owner_id, nonce="e" * 24),
        )
        after_delete = client.get(path, headers=signed(method="GET", path=path, body=b"", owner=owner_id, nonce="f" * 24))

    assert created.status_code == 200
    assert listed.status_code == 200
    assert created.json()["content"] == "Synthetic student preference."
    assert created.json()["expires_at"] is not None
    assert listed.json()["facts"][0]["fact_id"] == fact_id
    assert listed.json()["facts"][0]["expires_at"] is not None
    assert rejected.status_code == 404
    assert deleted.json() == {"status": "deleted"}
    assert after_delete.json() == {"facts": []}
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(UserMemoryFact)) == 0
    assert sum(item["event"] == "stage_end" and item["stage"] == "memory_write" for item in emitted) == 2
    assert any(
        item["event"] == "stage_failure"
        and item["stage"] == "memory_write"
        and item["error_type"] == "RavenNativeSourceDenied"
        for item in emitted
    )
    assert "Synthetic student preference" not in json.dumps(emitted)
