from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.integrations.chat_access import ResolvedChatAccess
from scr.integrations.chat_resources import (
    NativeChatResourceService,
    _decode_native_cursor,
    _encode_native_cursor,
    _rfc3339,
    configured_native_read_facade,
)
from scr.integrations.raven_native_history import (
    NativeHeaderResource,
    NativeHistoryCursor,
    NativeMessagePageResource,
    NativeMessageResource,
    NativeRavenReadFacade,
)
from scr.stores.access.backend_client import StudentAccessContext


_NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _access(*, owner: str = "student-a", site: str = "raven.localhost", channel: str = "thread-a") -> ResolvedChatAccess:
    return ResolvedChatAccess(
        chat_id=uuid4(),
        owner=StudentAccessContext(user_id=owner, role="student", course_offering_ids=()),
        owner_kind="raven",
        site=site,
        channel_id=channel,
        session_factory=lambda: None,
        cursor_secret=b"c" * 32,
    )


def test_native_history_cursor_round_trip_is_bound_to_owner_site_and_channel() -> None:
    access = _access()
    cursor = NativeHistoryCursor(timestamp=_NOW, message_id="raven-message-a")
    token = _encode_native_cursor(cursor, access=access)

    assert _decode_native_cursor(token, access=access) == cursor
    with pytest.raises(ValueError):
        _decode_native_cursor(token, access=_access(owner="student-b"))
    with pytest.raises(ValueError):
        _decode_native_cursor(token, access=_access(channel="thread-b"))
    # The MAC must reject an otherwise valid-looking, one-character mutation.
    replacement = "A" if token[-1] != "A" else "B"
    with pytest.raises(ValueError):
        _decode_native_cursor(token[:-1] + replacement, access=access)


def test_native_resource_service_rejects_local_or_wrong_site_before_reader_call() -> None:
    service = NativeChatResourceService()
    facade = object.__new__(NativeRavenReadFacade)
    local = ResolvedChatAccess(
        chat_id=uuid4(),
        owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        owner_kind="local",
        site=None,
        channel_id=None,
        session_factory=lambda: None,
        cursor_secret=b"c" * 32,
    )

    import asyncio

    with pytest.raises(PermissionError):
        asyncio.run(service.get_header(access=local, facade=facade))

    wrong_site = _access(site="other.localhost")
    # A real facade exposes its configured site. Assign only that scalar to
    # prove the access guard runs before any reader method.
    facade._site = "raven.localhost"
    with pytest.raises(PermissionError):
        asyncio.run(service.get_header(access=wrong_site, facade=facade))


def test_rfc3339_normalizes_aware_timestamp() -> None:
    assert _rfc3339(_NOW) == "2026-10-01T12:00:00Z"


def test_native_resource_service_forwards_only_verified_access_and_bound_cursor() -> None:
    """Native header/history/rename calls use server-held owner/site/channel only."""

    access = _access()
    service = NativeChatResourceService()
    facade = object.__new__(NativeRavenReadFacade)
    facade._site = "raven.localhost"
    calls: list[tuple[str, dict[str, object]]] = []
    cursor = NativeHistoryCursor(timestamp=_NOW, message_id="before-a")
    token = _encode_native_cursor(cursor, access=access)
    header = NativeHeaderResource(
        site="raven.localhost", conversation_channel_id="thread-a",
        title="Manual title", title_source="manual", created_at=_NOW,
        last_activity_at=_NOW, last_activity_is_creation_fallback=False,
    )
    page = NativeMessagePageResource(
        messages=(
            NativeMessageResource(
                site="raven.localhost", conversation_channel_id="thread-a",
                message_channel_id="parent-a", message_id="message-a", role="user",
                content="Verified native content", timestamp=_NOW,
            ),
        ),
        next_cursor=cursor,
        has_more=True,
    )

    def get_header(**kwargs):
        calls.append(("header", kwargs))
        return header

    def list_messages(**kwargs):
        calls.append(("messages", kwargs))
        return page

    def rename(**kwargs):
        calls.append(("rename", kwargs))
        return header

    facade.get_header = get_header
    facade.list_messages = list_messages
    facade.rename = rename

    assert asyncio.run(service.get_header(access=access, facade=facade)) == header
    assert asyncio.run(
        service.list_messages(access=access, facade=facade, before=token, limit=25)
    ) == page
    assert asyncio.run(
        service.rename(access=access, facade=facade, title="Manual title")
    ) == header

    assert calls == [
        ("header", {"access": access.owner, "channel_id": "thread-a"}),
        (
            "messages",
            {"access": access.owner, "channel_id": "thread-a", "before": cursor, "limit": 25},
        ),
        ("rename", {"access": access.owner, "channel_id": "thread-a", "title": "Manual title"}),
    ]


def test_native_resource_service_rejects_tampered_cursor_before_reader_call() -> None:
    access = _access()
    service = NativeChatResourceService()
    facade = object.__new__(NativeRavenReadFacade)
    facade._site = "raven.localhost"
    facade.list_messages = lambda **_kwargs: (_ for _ in ()).throw(AssertionError("reader must not run"))

    with pytest.raises(ValueError, match="invalid native history cursor"):
        asyncio.run(
            service.list_messages(access=access, facade=facade, before="not-a-signed-cursor", limit=10)
        )


def test_configured_native_read_facade_requires_explicit_matching_installation() -> None:
    access = _access()
    facade = object.__new__(NativeRavenReadFacade)
    facade._site = "raven.localhost"
    app = SimpleNamespace(state=SimpleNamespace(raven_native_read_enabled=False))
    request = SimpleNamespace(app=app)

    # There is no projection to fall back to any more: an uninstalled reader
    # is an outage (every route maps it to 503), never ``None``.
    with pytest.raises(RuntimeError, match="not installed"):
        configured_native_read_facade(request, access=access)

    app.state.raven_native_read_enabled = True
    with pytest.raises(RuntimeError, match="not configured"):
        configured_native_read_facade(request, access=access)

    app.state.raven_native_read_facade = facade
    assert configured_native_read_facade(request, access=access) is facade

    facade._site = "other.localhost"
    with pytest.raises(RuntimeError, match="does not match"):
        configured_native_read_facade(request, access=access)
