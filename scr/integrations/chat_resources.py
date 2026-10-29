"""Bridge-only native header, title, and paginated message resources.

The legacy ``ChatResourceService`` (header/title/history over the retired
``chats``/``messages`` projection, with its version-1 cursor) was removed with
the non-native persistence mode.  Every resource now comes from the injected,
server-configured native Raven read facade or fails closed.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
import hashlib
import hmac
import json
from typing import Any

import anyio

from scr.DB.models.base import normalize_utc
from scr.stores.access import StudentAccessContext

from .chat_access import ResolvedChatAccess
from .raven_native_history import (
    NativeHeaderResource,
    NativeHistoryCursor,
    NativeMessagePageResource,
    NativeRavenReadFacade,
)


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


def get_native_chat_resource_service() -> NativeChatResourceService:
    return NativeChatResourceService()


def configured_native_read_facade(request, *, access: ResolvedChatAccess) -> NativeRavenReadFacade:
    """Return the explicitly installed native reader, or refuse.

    Native persistence is the only mode, so there is no ``None`` answer to
    fall back on: a runtime without the installed reader is an outage, which
    every caller maps to 503 ``native_read_not_configured``.  Before the legacy
    mode was retired this returned ``None`` here and the caller read the
    ``chats``/``messages`` projection instead -- which at the migrated head
    raised a database error and answered 500.
    """

    if access.owner_kind != "raven":
        raise RuntimeError("native Raven resources require bridge access")
    if not getattr(request.app.state, "raven_native_read_enabled", False):
        raise RuntimeError("native Raven read facade is not installed")
    facade = getattr(request.app.state, "raven_native_read_facade", None)
    if not isinstance(facade, NativeRavenReadFacade):
        raise RuntimeError("native Raven read facade is not configured")
    if facade.site != access.site:
        raise RuntimeError("native Raven read facade site does not match bridge site")
    return facade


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
