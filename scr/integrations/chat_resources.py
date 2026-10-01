"""Shared owner-scoped header, title, and paginated message resources."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
from typing import Any
from uuid import UUID

import anyio

from scr.DB.crud.chat_resources import OwnedChatHeader, OwnedChatResourceRepository
from scr.DB.crud.messages import MessagePageCursor
from scr.DB.models.base import normalize_utc
from scr.stores.access.backend_client import StudentAccessContext

from .chat_access import ResolvedChatAccess
from .raven_native_history import (
    NativeHeaderResource,
    NativeHistoryCursor,
    NativeMessagePageResource,
    NativeRavenReadFacade,
)


@dataclass(frozen=True)
class ChatHeaderResource:
    chat_id: UUID
    title: str
    title_source: str


@dataclass(frozen=True)
class ChatMessageResource:
    message_id: UUID
    role: str
    content: str
    timestamp: str
    model_used: str
    response_time_ms: int | None
    feedback: str | None


@dataclass(frozen=True)
class ChatMessagePageResource:
    messages: tuple[ChatMessageResource, ...]
    next_cursor: str | None
    has_more: bool


class ChatResourceService:
    """No route-specific ownership logic and no database session across awaits."""

    async def get_header(self, *, access: ResolvedChatAccess) -> ChatHeaderResource:
        def read() -> OwnedChatHeader:
            with access.session_factory() as session:
                with session.begin():
                    return OwnedChatResourceRepository(session).get_header(owner=access.owner, chat_id=access.chat_id)

        header = await anyio.to_thread.run_sync(read)
        return ChatHeaderResource(chat_id=header.chat_id, title=header.title, title_source=header.title_source)

    async def rename(self, *, access: ResolvedChatAccess, title: str) -> ChatHeaderResource:
        def write() -> OwnedChatHeader:
            with access.session_factory() as session:
                with session.begin():
                    return OwnedChatResourceRepository(session).set_manual_title(
                        owner=access.owner, chat_id=access.chat_id, title=title
                    )

        header = await anyio.to_thread.run_sync(write)
        return ChatHeaderResource(chat_id=header.chat_id, title=header.title, title_source=header.title_source)

    async def list_messages(
        self, *, access: ResolvedChatAccess, before: str | None, limit: int = 30
    ) -> ChatMessagePageResource:
        cursor = _decode_cursor(before, access=access) if before else None

        def read() -> ChatMessagePageResource:
            with access.session_factory() as session:
                with session.begin():
                    page = OwnedChatResourceRepository(session).list_messages(
                        owner=access.owner, chat_id=access.chat_id, before=cursor, limit=limit
                    )
                    # ORM instances expire at transaction close.  Project every
                    # scalar while the session is alive so no detached row can
                    # escape through the transport result.
                    return ChatMessagePageResource(
                        messages=tuple(
                            ChatMessageResource(
                                message_id=row.id,
                                role=row.role,
                                content=row.content,
                                timestamp=_rfc3339(row.timestamp),
                                model_used=row.model_used,
                                response_time_ms=row.response_time_ms,
                                feedback=row.feedback,
                            )
                            for row in page.messages
                        ),
                        next_cursor=_encode_cursor(page.next_cursor, access=access) if page.next_cursor else None,
                        has_more=page.has_more,
                    )

        return await anyio.to_thread.run_sync(read)


class NativeChatResourceService:
    """Async boundary for the injected, server-configured native Raven reader."""

    async def get_header(
        self, *, access: ResolvedChatAccess, facade: NativeRavenReadFacade
    ) -> NativeHeaderResource:
        if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext):
            raise PermissionError("native Raven resources require bridge access")
        if access.site != facade.site or not access.channel_id:
            raise PermissionError("native Raven source is not configured for this chat")
        return await anyio.to_thread.run_sync(
            lambda: facade.get_header(access=access.owner, channel_id=access.channel_id)
        )

    async def list_messages(
        self,
        *,
        access: ResolvedChatAccess,
        facade: NativeRavenReadFacade,
        before: str | None,
        limit: int,
    ) -> NativeMessagePageResource:
        if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext):
            raise PermissionError("native Raven resources require bridge access")
        if access.site != facade.site or not access.channel_id:
            raise PermissionError("native Raven source is not configured for this chat")
        cursor = _decode_native_cursor(before, access=access) if before else None
        return await anyio.to_thread.run_sync(
            lambda: facade.list_messages(
                access=access.owner, channel_id=access.channel_id, before=cursor, limit=limit
            )
        )

    async def rename(
        self, *, access: ResolvedChatAccess, facade: NativeRavenReadFacade, title: str
    ) -> NativeHeaderResource:
        if access.owner_kind != "raven" or not isinstance(access.owner, StudentAccessContext):
            raise PermissionError("native Raven resources require bridge access")
        if access.site != facade.site or not access.channel_id:
            raise PermissionError("native Raven source is not configured for this chat")
        return await anyio.to_thread.run_sync(
            lambda: facade.rename(access=access.owner, channel_id=access.channel_id, title=title)
        )


def get_chat_resource_service() -> ChatResourceService:
    """One stateless facade; request access carries the initialized factory."""

    return ChatResourceService()


def get_native_chat_resource_service() -> NativeChatResourceService:
    return NativeChatResourceService()


def configured_native_read_facade(request, *, access: ResolvedChatAccess) -> NativeRavenReadFacade | None:
    """Select native reads only through an explicit server-side installation.

    A local cookie route never becomes a native route.  Enabling native mode
    without a reader is an outage, not permission to read legacy projections.
    """

    if access.owner_kind != "raven":
        return None
    if not getattr(request.app.state, "raven_native_read_enabled", False):
        return None
    facade = getattr(request.app.state, "raven_native_read_facade", None)
    if not isinstance(facade, NativeRavenReadFacade):
        raise RuntimeError("native Raven read facade is not configured")
    if facade.site != access.site:
        raise RuntimeError("native Raven read facade site does not match bridge site")
    return facade


def _encode_cursor(cursor: MessagePageCursor, *, access: ResolvedChatAccess) -> str:
    raw = json.dumps(
        {
            "v": 1,
            "owner_kind": access.owner_kind,
            "owner": access.owner_key,
            "site": access.site or "",
            "chat_id": str(access.chat_id),
            "timestamp": _rfc3339(cursor.timestamp),
            "message_id": str(cursor.message_id),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    signature = hmac.new(access.cursor_secret, raw, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw + signature).decode("ascii").rstrip("=")


def _decode_cursor(token: str, *, access: ResolvedChatAccess) -> MessagePageCursor:
    if not isinstance(token, str) or not 1 <= len(token) <= 2048 or not token.isascii() or any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in token
    ):
        raise ValueError("invalid history cursor")
    try:
        combined = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if len(combined) <= 32:
            raise ValueError
        raw, supplied = combined[:-32], combined[-32:]
        expected = hmac.new(access.cursor_secret, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        data = json.loads(raw)
        timestamp = datetime.fromisoformat(data["timestamp"].replace("Z", "+00:00"))
        message_id = UUID(data["message_id"])
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid history cursor") from exc
    if (
        data.get("v") != 1
        or data.get("owner_kind") != access.owner_kind
        or data.get("owner") != access.owner_key
        or data.get("site") != (access.site or "")
        or data.get("chat_id") != str(access.chat_id)
        or timestamp.tzinfo is None
    ):
        raise ValueError("invalid history cursor")
    return MessagePageCursor(timestamp=normalize_utc(timestamp), message_id=message_id)


def _encode_native_cursor(cursor: NativeHistoryCursor, *, access: ResolvedChatAccess) -> str:
    if access.owner_kind != "raven" or not access.site or not access.channel_id:
        raise ValueError("native history cursor requires Raven access")
    raw = json.dumps(
        {
            "v": 2,
            "source": "native",
            "owner": access.owner_key,
            "site": access.site,
            "channel_id": access.channel_id,
            "timestamp": _rfc3339(cursor.timestamp),
            "message_id": cursor.message_id,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    signature = hmac.new(access.cursor_secret, raw, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw + signature).decode("ascii").rstrip("=")


def _decode_native_cursor(token: str, *, access: ResolvedChatAccess) -> NativeHistoryCursor:
    if not isinstance(token, str) or not 1 <= len(token) <= 2048 or not token.isascii() or any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in token
    ):
        raise ValueError("invalid native history cursor")
    try:
        combined = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if len(combined) <= 32:
            raise ValueError
        raw, supplied = combined[:-32], combined[-32:]
        expected = hmac.new(access.cursor_secret, raw, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        data = json.loads(raw)
        timestamp = datetime.fromisoformat(data["timestamp"].replace("Z", "+00:00"))
        message_id = data["message_id"]
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid native history cursor") from exc
    if (
        data.get("v") != 2
        or data.get("source") != "native"
        or data.get("owner") != access.owner_key
        or data.get("site") != access.site
        or data.get("channel_id") != access.channel_id
        or not isinstance(message_id, str)
        or not message_id
        or len(message_id) > 255
        or timestamp.tzinfo is None
    ):
        raise ValueError("invalid native history cursor")
    return NativeHistoryCursor(timestamp=normalize_utc(timestamp), message_id=message_id)


def _rfc3339(value: datetime) -> str:
    normalized = normalize_utc(value)
    return normalized.astimezone(UTC).isoformat().replace("+00:00", "Z")
