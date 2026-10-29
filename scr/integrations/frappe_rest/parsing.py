"""Pure parsing of Frappe REST values into typed values (no I/O)."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from zoneinfo import ZoneInfo

__all__ = [
    "FrappeValueError",
    "frappe_bool",
    "frappe_datetime",
    "message_source_revision",
    "required_name",
    "sniff_image_media_type",
]

_MAX_REVISION = 2_147_483_647


class FrappeValueError(ValueError):
    """A REST value is missing or not in the documented shape."""


def required_name(value: Any) -> str:
    """A Frappe document name / user id: non-empty, bounded, no controls."""

    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or value != value.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise FrappeValueError("Frappe identifier is invalid")
    return value


def frappe_bool(value: Any) -> bool:
    """Frappe ``Check`` fields arrive as 0/1 (sometimes as booleans)."""

    if value in (0, 1, True, False):
        return bool(value)
    raise FrappeValueError("Frappe check value is invalid")


def frappe_datetime(value: Any, zone: ZoneInfo) -> datetime:
    """A Frappe ``Datetime`` (naive, in the site's time zone) as aware UTC."""

    if not isinstance(value, str) or not value:
        raise FrappeValueError("Frappe datetime is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace(" ", "T", 1))
    except ValueError:
        raise FrappeValueError("Frappe datetime is invalid") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(UTC)


def message_source_revision(*, content: str, is_edited: bool) -> int:
    """Our revision number for one Raven message's current text.

    Raven keeps no edit counter, and ``modified`` also moves on a reaction, so
    neither can say whether the *text* changed.  An unedited message is
    revision 0 (the identity every existing job id uses); an edited one is a
    positive 31-bit number derived from its text, so a reaction never makes a
    new revision and a real edit almost surely does.
    """

    if not is_edited:
        return 0
    value = int.from_bytes(sha256(content.encode("utf-8")).digest()[:4], "big") & _MAX_REVISION
    return value or 1


def sniff_image_media_type(content: bytes) -> str | None:
    """The image type from its magic bytes; never from a name or a header."""

    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None
