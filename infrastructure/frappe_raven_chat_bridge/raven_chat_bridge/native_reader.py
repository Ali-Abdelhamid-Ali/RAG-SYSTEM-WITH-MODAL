"""Signed Raven evidence reader for the configured FastAPI service.

The methods remain routable by Frappe but reject browser traffic: each request
needs a purpose-bound ``native-read`` service signature and the same fresh
student/bot/thread proof as the handoff path before returning plain text.
"""

from __future__ import annotations

from datetime import UTC, datetime
from html import unescape
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe

from .events import _authorized_thread_bot, _require_callback_request, _text
from .service_auth import service_purpose

_MAX_HISTORY = 100
_SOURCE_FIELDS = [
    "name", "channel_id", "owner", "is_bot_message", "bot", "text", "message_type", "creation",
    "rag_chat_source_revision",
]


@frappe.whitelist(allow_guest=True, methods=["POST"])
def resolve_native_source(
    *, owner_user_id: str, channel_id: str, message_id: str, expected_role: str
) -> dict:
    """Return one server-verified source; signed service authentication only."""

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    source, bot, channel = _verified_source(
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        message_id=message_id,
        expected_role=expected_role,
    )
    return _payload(source=source, owner_user_id=owner_user_id, bot=bot, channel=channel)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_history_window(
    *, owner_user_id: str, channel_id: str, message_id: str, expected_final_role: str, limit: int
) -> dict:
    """Return a chronological, verified bounded window ending at one source."""

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    target, bot, channel = _verified_source(
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        message_id=message_id,
        expected_role=expected_final_role,
    )
    page_limit = _limit(limit)
    selected, has_more_before = _thread_records_before(channel=channel, target=target, limit=page_limit)
    sources = []
    for record in selected:
        role = "assistant" if getattr(record, "is_bot_message", False) else "user"
        verified, _, verified_channel = _verified_source(
            owner_user_id=owner_user_id,
            channel_id=channel_id,
            message_id=record.name,
            expected_role=role,
            bot=bot,
            channel=channel,
        )
        sources.append(_payload(source=verified, owner_user_id=owner_user_id, bot=bot, channel=verified_channel))
    if not sources or sources[-1]["message_id"] != target.name:
        raise frappe.ValidationError("Raven native history does not end at the requested source")
    return {"sources": sources, "has_more_before": has_more_before}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_conversation(*, owner_user_id: str, channel_id: str) -> dict:
    """Return only server-verified conversation metadata for canonical reads."""

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    _identifier(owner_user_id, "owner")
    _identifier(channel_id, "channel")
    bot = _authorized_thread_bot(owner_user_id, channel_id)
    if bot is None:
        raise frappe.PermissionError("Raven native thread is not authorized")
    channel = frappe.get_doc("Raven Channel", channel_id)
    created = _utc(getattr(channel, "creation", None), "channel creation")
    last_raw = getattr(channel, "last_message_timestamp", None)
    last = _utc(last_raw, "channel last message") if isinstance(last_raw, datetime) else created
    return {
        "owner_user_id": owner_user_id,
        "site": _site(),
        "conversation_channel_id": channel_id,
        "assigned_bot_id": bot.name,
        "created_at": _rfc3339(created),
        "last_activity_at": _rfc3339(last),
        "last_activity_is_creation_fallback": not isinstance(last_raw, datetime),
    }


@frappe.whitelist(allow_guest=True, methods=["POST"])
def native_history_page(
    *, owner_user_id: str, channel_id: str, before_timestamp: str | None = None,
    before_message_id: str | None = None, limit: int = 30,
) -> dict:
    """Return one newest-first native page; cursor values are server-checked."""

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    _identifier(owner_user_id, "owner")
    _identifier(channel_id, "channel")
    page_limit = _limit(limit)
    bot = _authorized_thread_bot(owner_user_id, channel_id)
    if bot is None:
        raise frappe.PermissionError("Raven native thread is not authorized")
    channel = frappe.get_doc("Raven Channel", channel_id)
    before = _before_key(before_timestamp, before_message_id)
    records, has_more = _thread_page(channel=channel, before=before, limit=page_limit)
    messages = []
    for record in records:
        role = "assistant" if getattr(record, "is_bot_message", False) else "user"
        verified, _, verified_channel = _verified_source(
            owner_user_id=owner_user_id, channel_id=channel_id, message_id=record.name,
            expected_role=role, bot=bot, channel=channel,
        )
        messages.append(_payload(source=verified, owner_user_id=owner_user_id, bot=bot, channel=verified_channel))
    return {"sources": messages, "has_more": has_more}


def _verified_source(
    *,
    owner_user_id: str,
    channel_id: str,
    message_id: str,
    expected_role: str,
    bot=None,
    channel=None,
):
    _identifier(owner_user_id, "owner")
    _identifier(channel_id, "channel")
    _identifier(message_id, "message")
    if expected_role not in {"user", "assistant"}:
        raise frappe.ValidationError("Raven native role is invalid")
    bot = bot or _authorized_thread_bot(owner_user_id, channel_id)
    if bot is None:
        raise frappe.PermissionError("Raven native thread is not authorized")
    channel = channel or frappe.get_doc("Raven Channel", channel_id)
    source = frappe.get_doc("Raven Message", message_id)
    role = "assistant" if getattr(source, "is_bot_message", False) else "user"
    if role != expected_role or not _is_valid_source(source, role=role, owner=owner_user_id, channel=channel, bot=bot):
        raise frappe.PermissionError("Raven native source is not authorized")
    if not _plain_text(source):
        raise frappe.ValidationError("Raven native source is not plain text")
    return source, bot, channel


def _thread_records_before(*, channel, target, limit: int) -> tuple[list, bool]:
    """Read a keyset-bounded thread window ending at target, plus its root."""

    # Frappe stores its local naive datetime domain in MariaDB. Bind that
    # exact domain for the SQL keyset predicate; convert to UTC only after
    # evidence is selected for transport.
    target_created, target_name = _db_message_key(target)
    rows = frappe.db.sql(
        """SELECT name, channel_id, owner, is_bot_message, bot, text, message_type, creation, rag_chat_source_revision
        FROM `tabRaven Message`
        WHERE channel_id=%s
          AND (message_type IS NULL OR LOWER(message_type) = 'text')
          AND (creation < %s OR (creation=%s AND name <= %s))
        ORDER BY creation DESC, name DESC
        LIMIT %s""",
        (channel.name, target_created, target_created, target_name, limit + 1),
        as_dict=True,
    )
    records = [_as_document(row) for row in rows]
    root_id = getattr(channel, "channel_name", None)
    if isinstance(root_id, str) and root_id and root_id not in {getattr(record, "name", None) for record in records}:
        root = frappe.get_doc("Raven Message", root_id)
        if _db_message_key(root) <= (target_created, target_name):
            records.append(root)
    # Merge the proven root before trimming. Appending it after the trim could
    # return more than ``limit`` rows and falsely imply a contiguous range.
    records.sort(key=_db_message_key, reverse=True)
    has_more_before = len(records) > limit
    records = records[:limit]
    records.sort(key=_db_message_key)
    if target.name not in {getattr(record, "name", None) for record in records}:
        raise frappe.ValidationError("Raven native history target is not in its bounded window")
    return records, has_more_before


def _thread_page(*, channel, before: tuple[datetime, str] | None, limit: int) -> tuple[list, bool]:
    where = "channel_id=%s"
    values: list = [channel.name]
    if before is not None:
        where += " AND (creation < %s OR (creation=%s AND name < %s))"
        values.extend([before[0], before[0], before[1]])
    values.append(limit + 1)
    rows = frappe.db.sql(
        f"""SELECT name, channel_id, owner, is_bot_message, bot, text, message_type, creation, rag_chat_source_revision
        FROM `tabRaven Message` WHERE {where}
          AND (message_type IS NULL OR LOWER(message_type) = 'text')
        ORDER BY creation DESC, name DESC LIMIT %s""",
        tuple(values), as_dict=True,
    )
    records = [_as_document(row) for row in rows]
    root_id = getattr(channel, "channel_name", None)
    if isinstance(root_id, str) and root_id and root_id not in {getattr(record, "name", None) for record in records}:
        root = frappe.get_doc("Raven Message", root_id)
        if before is None or _db_message_key(root) < before:
            records.append(root)
    records.sort(key=_db_message_key, reverse=True)
    has_more = len(records) > limit
    return records[:limit], has_more


def _payload(*, source, owner_user_id: str, bot, channel) -> dict:
    created = _utc(getattr(channel, "creation", None), "channel creation")
    last_raw = getattr(channel, "last_message_timestamp", None)
    last = _utc(last_raw, "channel last message") if isinstance(last_raw, datetime) else created
    message_channel_id = getattr(source, "channel_id", None)
    _identifier(message_channel_id, "message channel")
    source_revision = getattr(source, "rag_chat_source_revision", 0)
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or source_revision < 0:
        raise frappe.ValidationError("Raven native source revision is invalid")
    return {
        # Raven assistant rows can be owned by a system user. The authorized
        # student identity comes from the verified parent DM/thread binding.
        "owner_user_id": owner_user_id,
        "assigned_bot_id": bot.name,
        "conversation_channel_id": channel.name,
        "message_channel_id": message_channel_id,
        # Raven AI threads use channel_name as a root message key, never title.
        "source_title": None,
        "channel_created_at": _rfc3339(created),
        "channel_last_activity_at": _rfc3339(last),
        "message_id": source.name,
        "source_revision": source_revision,
        "content": _transcript_text(source),
        "content_type": "plain",
        "message_created_at": _rfc3339(_utc(getattr(source, "creation", None), "message creation")),
        "role": "assistant" if getattr(source, "is_bot_message", False) else "user",
    }


def _is_valid_source(source, *, role: str, owner: str, channel, bot) -> bool:
    source_channel = getattr(source, "channel_id", None)
    if role == "assistant":
        return bool(
            source_channel == channel.name
            and getattr(source, "bot", None) == getattr(bot, "raven_user", None)
        )
    root_id = getattr(channel, "channel_name", None)
    root_parent_channel = (
        frappe.db.get_value("Raven Message", root_id, "channel_id")
        if isinstance(root_id, str) and root_id
        else None
    )
    return bool(
        getattr(source, "owner", None) == owner
        and (
            source_channel == channel.name
            or (getattr(source, "name", None) == root_id and source_channel == root_parent_channel)
        )
    )


def _plain_text(source) -> bool:
    kind = getattr(source, "message_type", None)
    # Raven's Text message is rendered HTML in storage. `_text` uses Raven's
    # server sanitizer to derive transcript text; rich/non-Text content is
    # never passed through as a model prompt.
    return (kind is None or (isinstance(kind, str) and kind.casefold() == "text")) and bool(
        _transcript_text(source)
    )


def _transcript_text(source) -> str:
    """Recover exactly the bridge's own escaped assistant representation.

    ``_safe_raven_html`` is the only rich storage format this reader accepts
    for a bot reply.  Treating arbitrary HTML as transcript text would both
    lose entities/newlines and admit presentation markup into model context.
    """

    raw = getattr(source, "text", None)
    if not getattr(source, "is_bot_message", False):
        return _text(source)
    return _canonical_bridge_reply_text(raw)


def _canonical_bridge_reply_text(raw) -> str:
    """Accept only the bridge's normalized ``<p>``/``<br>`` reply DOM.

    Raven's BeautifulSoup persistence changes ``<br>`` to ``<br/>``.  This
    parser admits those equivalent forms and decodes escaped plaintext, while
    rejecting arbitrary presentation HTML as model transcript material.
    """

    if not isinstance(raw, str) or not raw.startswith("<p>") or not raw.endswith("</p>"):
        return ""
    body = raw[3:-4]
    body = re.sub(r"<br\s*/?>", "\n", body)
    if "<" in body or ">" in body:
        return ""
    return unescape(body)


def _message_key(source) -> tuple[datetime, str]:
    return _utc(getattr(source, "creation", None), "message creation"), str(getattr(source, "name", ""))


def _db_message_key(source) -> tuple[datetime, str]:
    value = getattr(source, "creation", None)
    if not isinstance(value, datetime):
        raise frappe.ValidationError("Raven native message creation is unavailable")
    return value, str(getattr(source, "name", ""))


def _limit(value) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise frappe.ValidationError("Raven native history limit is invalid") from None
    if not 1 <= parsed <= _MAX_HISTORY:
        raise frappe.ValidationError("Raven native history limit is invalid")
    return parsed


def _identifier(value, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 255:
        raise frappe.ValidationError(f"Raven native {label} is invalid")
    return value


def _utc(value, label: str) -> datetime:
    if not isinstance(value, datetime):
        raise frappe.ValidationError(f"Raven native {label} is unavailable")
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(UTC)
    configured = frappe.conf.get("raven_chat_bridge_timezone")
    if not isinstance(configured, str) or not configured:
        raise frappe.ValidationError("Raven native timezone must be configured")
    try:
        zone = ZoneInfo(configured)
    except ZoneInfoNotFoundError:
        raise frappe.ValidationError("Raven native timezone is invalid") from None
    return value.replace(tzinfo=zone).astimezone(UTC)


def _rfc3339(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _site() -> str:
    site = getattr(getattr(frappe, "local", None), "site", None)
    return _identifier(site, "site")


def _before_key(timestamp: str | None, message_id: str | None) -> tuple[datetime, str] | None:
    if timestamp is None and message_id is None:
        return None
    if not isinstance(timestamp, str) or not isinstance(message_id, str):
        raise frappe.ValidationError("Raven native history cursor is invalid")
    try:
        utc = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        raise frappe.ValidationError("Raven native history cursor is invalid") from None
    if utc.tzinfo is None or utc.utcoffset() is None:
        raise frappe.ValidationError("Raven native history cursor is invalid")
    return _database_time(utc.astimezone(UTC)), _identifier(message_id, "cursor message")


def _database_time(value: datetime) -> datetime:
    configured = frappe.conf.get("raven_chat_bridge_timezone")
    if not isinstance(configured, str) or not configured:
        raise frappe.ValidationError("Raven native timezone must be configured")
    try:
        return value.astimezone(ZoneInfo(configured)).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        raise frappe.ValidationError("Raven native timezone is invalid") from None


def _as_document(row):
    if isinstance(row, dict):
        return frappe._dict(row) if hasattr(frappe, "_dict") else type("RavenRow", (), row)()
    return row
