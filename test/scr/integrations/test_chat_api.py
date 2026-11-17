from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

import scr.integrations.chat_api as chat_api
from scr.integrations.chat_access import ResolvedChatAccess
from scr.integrations.raven_native_history import (
    NativeConversationMetadata,
    NativeConversationState,
    NativeHistoryCursor,
    NativeHistoryPage,
    NativeRavenReadFacade,
)
from scr.integrations.raven_native_source import RavenNativeSourceDenied, VerifiedRavenSource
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


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def test_signed_canonical_header_route_uses_metadata_scope_and_never_uses_a_cookie(monkeypatch) -> None:
    """The real route receives only the middleware-verified Raven authority."""

    chat_id = uuid4()
    key = ServiceKey(
        key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"m" * 32
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    chat_api.install_chat_api_routes(app)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: None, cursor_secret=b"c" * 32,
    )

    async def _resolve(request, chat_id, *, state_changing):
        assert chat_id == access.chat_id
        assert request.state.raven_service_auth_principal.owner_user_id == "student-a"
        return access

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    facade = object()

    class _Resources:
        async def get_header(self, *, access, facade: object):
            assert facade is facade_sentinel
            return SimpleNamespace(
                site="raven.localhost", conversation_channel_id="channel-a", title="Study", title_source="manual",
                created_at=now, last_activity_at=now, last_activity_is_creation_fallback=False,
            )

    facade_sentinel = facade
    monkeypatch.setattr(chat_api, "resolve_chat_access", _resolve)
    monkeypatch.setattr(chat_api, "configured_native_read_facade", lambda request, access: facade_sentinel)
    monkeypatch.setattr(chat_api, "get_native_chat_resource_service", lambda: _Resources())
    path = f"/v1/chats/{chat_id}"
    signed = sign_http_request(
        ServiceAuthRequest(method="GET", scheme="http", authority="rag-chat-api:8080", path=path, query="", headers={}, body=b""),
        key=key, owner_user_id="student-a", channel_id="channel-a", nonce="m" * 24,
    )
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        response = client.get(path, headers=signed)
        attempted_cookie_fallback = client.get(path, headers={"X-Chat-Owner": "student-a", "X-Raven-Channel": "channel-a"})
    assert response.status_code == 200
    payload = response.json()
    # The legacy projection arm is gone: the route always answers natively.
    assert payload["source"] == "native"
    assert payload["chat_id"] is None
    assert payload["native_conversation"] == {"site": "raven.localhost", "conversation_channel_id": "channel-a"}
    assert payload["title"] == "Study"
    assert payload["title_source"] == "manual"
    assert attempted_cookie_fallback.status_code == 401


def test_signed_title_and_history_route_composition_preserves_page_cursor(monkeypatch) -> None:
    """Route composition preserves title and page values from its resolved service."""

    chat_id = uuid4()
    user_message_id = uuid4()
    key = ServiceKey(
        key_id="metadata-a", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"m" * 32
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="x" * 32)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    chat_api.install_chat_api_routes(app)
    access = ResolvedChatAccess(
        chat_id=chat_id,
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="raven", site="raven.localhost", channel_id="channel-a",
        session_factory=lambda: None, cursor_secret=b"c" * 32,
    )
    resource_calls: list[tuple[str, object]] = []
    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    facade = object()

    async def _resolve(request, chat_id, *, state_changing):
        if request.state.raven_service_auth_principal.owner_user_id != "student-a":
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="not_found")
        return access

    class _Resources:
        async def rename(self, *, access, facade, title):
            resource_calls.append(("rename", title))
            return SimpleNamespace(
                site="raven.localhost", conversation_channel_id="channel-a", title=title, title_source="manual",
                created_at=now, last_activity_at=now, last_activity_is_creation_fallback=False,
            )

        async def list_messages(self, *, access, facade, before, limit):
            resource_calls.append(("messages", (before, limit)))
            return SimpleNamespace(
                messages=[
                    SimpleNamespace(
                        site="raven.localhost",
                        conversation_channel_id="channel-a",
                        message_channel_id="channel-a",
                        message_id=str(user_message_id),
                        role="user",
                        content="Question",
                        timestamp=now,
                    )
                ],
                next_cursor=NativeHistoryCursor(timestamp=now, message_id=str(user_message_id)),
                has_more=True,
            )

    monkeypatch.setattr(chat_api, "resolve_chat_access", _resolve)
    monkeypatch.setattr(chat_api, "configured_native_read_facade", lambda request, access: facade)
    monkeypatch.setattr(chat_api, "get_native_chat_resource_service", lambda: _Resources())
    base = f"/v1/chats/{chat_id}"

    def headers(*, method: str, path: str, query: str = "", body: bytes, owner: str, nonce: str) -> dict[str, str]:
        return sign_http_request(
            ServiceAuthRequest(method=method, scheme="http", authority="rag-chat-api:8080", path=path, query=query, headers={"content-type": "application/json"} if body else {}, body=body),
            key=key, owner_user_id=owner, channel_id="channel-a", nonce=nonce,
        )

    rename_body = b'{"title":"Cardiology review"}'
    history_path = f"{base}/messages"
    history_query = "before=cursor-a&limit=10"
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        renamed = client.patch(base, content=rename_body, headers=headers(method="PATCH", path=base, body=rename_body, owner="student-a", nonce="r" * 24))
        page = client.get(f"{history_path}?{history_query}", headers=headers(method="GET", path=history_path, query=history_query, body=b"", owner="student-a", nonce="h" * 24))
        wrong_owner = client.get(history_path, headers=headers(method="GET", path=history_path, body=b"", owner="student-b", nonce="x" * 24))
        invalid_title_body = b'{"title":""}'
        invalid_title = client.patch(base, content=invalid_title_body, headers=headers(method="PATCH", path=base, body=invalid_title_body, owner="student-a", nonce="i" * 24))
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Cardiology review"
    assert page.status_code == 200
    assert page.json()["messages"][0]["native_message"]["message_id"] == str(user_message_id)
    from scr.integrations.chat_resources import _decode_native_cursor

    # The route signs the next page with the resolved access, so only the same
    # owner/site/channel can present it back.
    assert _decode_native_cursor(page.json()["next_cursor"], access=access) == NativeHistoryCursor(
        timestamp=now, message_id=str(user_message_id)
    )
    assert page.json()["has_more"] is True
    # This mock-resolver branch is a route-composition check only. Actual
    # native owner rejection is covered below through the resolver and facade.
    assert wrong_owner.status_code == 404
    assert invalid_title.status_code == 422
    assert resource_calls == [("rename", "Cardiology review"), ("messages", ("cursor-a", 10))]


class _NativeConversationProvider:
    def __init__(self, *, owner_user_id: str, channel_id: str) -> None:
        self.owner_user_id = owner_user_id
        self.channel_id = channel_id

    def get_conversation(self, *, access, channel_id: str) -> NativeConversationMetadata:
        if access.user_id != self.owner_user_id or channel_id != self.channel_id:
            raise RavenNativeSourceDenied("native owner is not authorized")
        now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
        return NativeConversationMetadata(
            owner_user_id=self.owner_user_id,
            site="raven.localhost",
            conversation_channel_id=channel_id,
            assigned_bot_id="bot-1",
            created_at=now - timedelta(minutes=10),
            last_activity_at=now,
            last_activity_is_creation_fallback=False,
        )


class _NativeStateReader:
    def __init__(self) -> None:
        self.state = NativeConversationState(title="Renal review", title_source="generated")

    def get_state(self, *, access, site: str, channel_id: str) -> NativeConversationState:
        assert site == "raven.localhost"
        assert channel_id == "channel-a"
        return self.state

    def set_manual_title(self, *, access, site: str, channel_id: str, title: str) -> NativeConversationState:
        assert access.user_id == "student-a"
        self.state = NativeConversationState(title=title, title_source="manual")
        return self.state


class _NativeHistoryProvider:
    def __init__(self) -> None:
        self.before_values: list[NativeHistoryCursor | None] = []

    @staticmethod
    def _source(*, message_id: str, content: str, timestamp: datetime) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a",
            assigned_bot_id="bot-1",
            site="raven.localhost",
            conversation_channel_id="channel-a",
            message_channel_id="channel-a",
            source_title=None,
            channel_created_at=datetime(2026, 10, 1, 11, 50, tzinfo=UTC),
            channel_last_activity_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
            last_activity_is_creation_fallback=False,
            message_id=message_id,
            content=content,
            message_created_at=timestamp,
            role="assistant" if message_id.startswith("assistant") else "user",
            source_key="a" * 64,
            source_revision=1,
        )

    def list_page(self, *, access, channel_id: str, before, limit: int) -> NativeHistoryPage:
        self.before_values.append(before)
        if before is None:
            return NativeHistoryPage(
                messages=(self._source(message_id="assistant-2", content="Current answer", timestamp=datetime(2026, 10, 1, 12, 0, tzinfo=UTC)),),
                has_more=True,
            )
        assert before.message_id == "assistant-2"
        return NativeHistoryPage(
            messages=(self._source(message_id="user-1", content="Original question", timestamp=datetime(2026, 10, 1, 11, 59, tzinfo=UTC)),),
            has_more=False,
        )

    def history_through_source(self, **kwargs):
        raise AssertionError("not used by the header/history route")

    def resolve_verified_message(self, **kwargs):
        raise AssertionError("not used by the header/history route")


def _native_app(*, chat_id, key: ServiceKey) -> tuple[FastAPI, _NativeHistoryProvider]:
    history = _NativeHistoryProvider()
    facade = NativeRavenReadFacade(
        site="raven.localhost",
        conversation_provider=_NativeConversationProvider(owner_user_id="student-a", channel_id="channel-a"),
        history_provider=history,
        state_reader=_NativeStateReader(),
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(
        site="raven.localhost", service_token="x" * 32, cursor_secret="c" * 32
    )
    app.state.chat_service = SimpleNamespace(
        _adapter=SimpleNamespace(site="raven.localhost", chat_id_for_channel=lambda _channel: chat_id)
    )
    app.state.raven_chat_session_factory = lambda: None
    app.state.raven_native_read_enabled = True
    app.state.raven_native_read_facade = facade
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    chat_api.install_chat_api_routes(app)
    return app, history


def _metadata_headers(*, key: ServiceKey, method: str, path: str, owner: str, nonce: str, body: bytes = b"", query: str = "") -> dict[str, str]:
    return sign_http_request(
        ServiceAuthRequest(
            method=method,
            scheme="http",
            authority="rag-chat-api:8080",
            path=path,
            query=query,
            headers={"content-type": "application/json"} if body else {},
            body=body,
        ),
        key=key,
        owner_user_id=owner,
        channel_id="channel-a",
        nonce=nonce,
    )


def test_signed_native_header_history_and_title_use_actual_access_and_native_facade(monkeypatch, tmp_path, request) -> None:
    """A signed owner receives native-only identifiers and a signed cursor page."""

    chat_id = uuid4()
    key = ServiceKey(
        key_id="metadata-native", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"n" * 32
    )
    app, history = _native_app(chat_id=chat_id, key=key)
    from test.scr.integrations.test_raven_chat_service import _install_test_admission
    _install_test_admission(app, monkeypatch, tmp_path, request)
    base = f"/v1/chats/{chat_id}"
    history_path = f"{base}/messages"
    title_body = b'{"title":"Renal revision"}'
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        header = client.get(base, headers=_metadata_headers(key=key, method="GET", path=base, owner="student-a", nonce="a" * 24))
        first = client.get(history_path, headers=_metadata_headers(key=key, method="GET", path=history_path, owner="student-a", nonce="b" * 24))
        cursor = first.json()["next_cursor"]
        second = client.get(
            f"{history_path}?before={cursor}&limit=1",
            headers=_metadata_headers(
                key=key, method="GET", path=history_path, query=f"before={cursor}&limit=1", owner="student-a", nonce="c" * 24
            ),
        )
        renamed = client.patch(
            base, content=title_body,
            headers=_metadata_headers(key=key, method="PATCH", path=base, owner="student-a", nonce="d" * 24, body=title_body),
        )

    assert header.status_code == 200
    assert header.json() == {
        "source": "native", "chat_id": None,
        "native_conversation": {"site": "raven.localhost", "conversation_channel_id": "channel-a"},
        "title": "Renal review", "title_source": "generated",
        "created_at": "2026-10-01T11:50:00Z", "last_activity_at": "2026-10-01T12:00:00Z",
        "last_activity_is_creation_fallback": False,
    }
    assert first.status_code == 200
    assert first.json()["messages"] == [{
        "source": "native", "message_id": None,
        "native_message": {"site": "raven.localhost", "conversation_channel_id": "channel-a", "message_channel_id": "channel-a", "message_id": "assistant-2"},
        "role": "assistant", "content": "Current answer", "timestamp": "2026-10-01T12:00:00Z",
        "model_used": None, "response_time_ms": None, "feedback": None,
    }]
    assert first.json()["has_more"] is True and isinstance(cursor, str)
    assert second.status_code == 200
    assert second.json()["messages"][0]["native_message"]["message_id"] == "user-1"
    assert second.json()["next_cursor"] is None and second.json()["has_more"] is False
    assert renamed.status_code == 200
    assert renamed.json()["source"] == "native"
    assert renamed.json()["title"] == "Renal revision"
    assert renamed.json()["title_source"] == "manual"
    assert history.before_values[0] is None
    assert history.before_values[1] is not None and history.before_values[1].message_id == "assistant-2"


def test_signed_native_facade_denies_a_different_owner_after_access_resolution(monkeypatch, tmp_path, request) -> None:
    """The native reader, not a mocked route resolver, denies a mismatched owner."""

    chat_id = uuid4()
    key = ServiceKey(
        key_id="metadata-native", purpose=ServicePurpose.CHAT_METADATA, site="raven.localhost", secret=b"n" * 32
    )
    app, _ = _native_app(chat_id=chat_id, key=key)
    from test.scr.integrations.test_raven_chat_service import _install_test_admission
    _install_test_admission(app, monkeypatch, tmp_path, request)
    path = f"/v1/chats/{chat_id}"
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        response = client.get(
            path,
            headers=_metadata_headers(key=key, method="GET", path=path, owner="student-b", nonce="z" * 24),
        )
    assert response.status_code == 404
    assert response.json()["detail"] == "not_found"
