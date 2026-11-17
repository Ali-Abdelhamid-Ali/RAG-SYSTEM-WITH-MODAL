"""Pure parsing of Frappe REST values into typed values (no I/O)."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from scr.shared.image_type import sniff_image_media_type

__all__ = [
    "FrappeValueError",
    "frappe_bool",
    "frappe_datetime",
    "STUDENT_FILE_SUFFIXES",
    "file_message_filename",
    "is_question_image_message",
    "is_student_file_message",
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


#: A question image Raven stored as an ``Image`` message, or a DICOM file it
#: stored as a ``File`` (Raven types an upload by its MIME type; ``.dcm`` is
#: not an image to it).  ``scr.shared.image_input`` reads both.
_DICOM_SUFFIXES = (".dcm", ".dicom")


def is_question_image_message(row: Any) -> bool:
    """Whether a ``Raven Message`` row is an image (or DICOM file) a question can carry."""

    if not isinstance(row, dict):
        return False
    if row.get("message_type") == "Image":
        return True
    file_url = row.get("file")
    return (
        row.get("message_type") == "File"
        and isinstance(file_url, str)
        and file_url.lower().endswith(_DICOM_SUFFIXES)
    )



#: The file types a student may send to their private library (W6,
#: 2026-11-05): the same ones the mobile upload takes (``/v1/assistant/files``);
#: legacy ``.ppt`` since 2026-11-16.
STUDENT_FILE_SUFFIXES = (".pdf", ".docx", ".pptx", ".ppt", ".txt")


def is_student_file_message(row: Any) -> bool:
    """Whether a ``Raven Message`` row is a ``File`` that is not a question image (DICOM)."""

    return (
        isinstance(row, dict)
        and row.get("message_type") == "File"
        and isinstance(row.get("file"), str)
        and bool(row["file"])
        and not is_question_image_message(row)
    )


def file_message_filename(file_url: str) -> str:
    """The file name of a Raven file URL (``/private/files/<name>``), without its query."""

    name = unquote(file_url.split("?", 1)[0].rsplit("/", 1)[-1]).strip()
    if not name or len(name) > 255 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise FrappeValueError("Frappe file name is invalid")
    return name
