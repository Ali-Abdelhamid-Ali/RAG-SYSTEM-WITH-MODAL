"""One-use, batch-bound library selections for native Raven questions.

The browser can choose catalog identifiers, but it cannot attach them directly to
a durable job.  A session-authorized prepare call stores a short-lived selection
against the *exact* Raven ``message_batch_id`` that will be sent next.  The
message insert transaction consumes it once and persists the canonical snapshot
on that source Raven Message.  Queue retries subsequently read that immutable
source snapshot; they never consult a mutable UI preference.
"""

from __future__ import annotations

from . import pilot_scope

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any
from uuid import UUID, uuid4

import frappe

from .provisioning import (
    LIBRARY_BOUND_COURSE_FIELD,
    LIBRARY_CHAT_SELECTION_FIELD,
    LIBRARY_SELECTION_MESSAGE_FIELD,
    LIBRARY_SELECTION_TOKEN_FIELD,
    LIBRARY_SELECTION_TOKENS_FIELD,
    require_library_selection_custom_fields,
)

_SELECTION_TTL_SECONDS = 10 * 60
_MAX_PENDING_SELECTIONS = 32
_MAX_SELECTION_BYTES = 16 * 1024
_MAX_SELECTION_ITEMS = 50
_TOKEN_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_CLIENT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_COURSE_REF_RE = re.compile(r"^(?:course|lms-course)/[0-9a-f]{64}$")


@frappe.whitelist(methods=["POST"])
def prepare_library_selection(
    channel_id: str,
    client_id: str,
    course_ref: str | None = None,
    chapter_refs: object = None,
    private_resource_ids: object = None,
    lesson_refs: object = None,
    courses: object = None,
) -> dict[str, object]:
    """Prepare an exact-next-send selection using the authenticated Raven session.

    ``client_id`` is Raven's generated message batch UUID.  Repeating the same
    prepare request is idempotent; changing a prepared selection for that batch
    is rejected.  No owner identifier, API credential, or durable job identifier
    is accepted from the browser.
    """

    _bounded_channel_id(channel_id)
    _valid_client_id(client_id)
    # This verifies current session, membership, and this student's configured
    # bot before allocating any server-side selection state.
    owner = library_session_owner(channel_id)
    if courses is not None:
        if course_ref is not None or chapter_refs is not None or lesson_refs is not None or private_resource_ids is not None:
            raise frappe.ValidationError("mixed library selection versions")
        selection = _validate_selection({"courses": _json_list(courses, "courses")})
    else:
        selection = _selection_from_browser(course_ref, chapter_refs, private_resource_ids, lesson_refs)
    bound_course = bound_library_course(channel_id)
    if "courses" not in selection and bound_course is not None and bound_course != selection["course_ref"]:
        raise frappe.ValidationError("this assistant chat is already bound to a different course")
    token = _prepare(channel_id=channel_id, client_id=client_id, owner=owner, selection=selection)
    return {"channel_id": channel_id, "client_id": client_id, "selection_token": token, "selection": selection}


@frappe.whitelist(methods=["POST"])
def save_library_selection(channel_id: str, courses: object) -> dict[str, object]:
    """Save a session-owned preference; acceptance still re-authorizes every ID."""
    library_session_owner(channel_id)
    require_library_selection_custom_fields()
    selection = _validate_selection({"courses": _json_list(courses, "courses")})
    # Lock serializes explicit saves with the initial accepted-source fallback.
    frappe.db.get_value("Raven Channel", channel_id, LIBRARY_CHAT_SELECTION_FIELD, for_update=True)
    frappe.db.set_value("Raven Channel", channel_id, LIBRARY_CHAT_SELECTION_FIELD,
                        _encode_snapshot(selection), update_modified=False)
    return {"selection": selection}


def library_session_owner(channel_id: str) -> str:
    """Authorize only an owned assistant thread or its verified parent DM.

    Parent-DM access is limited to preparing the exact first-message library
    token or staging the student's own private attachment.  It never grants
    normal chat metadata, callback, or worker access.
    """
    from .events import _has_current_channel_access, _is_owned_parent_dm, _session_owner_for_thread, _student_and_bot

    _bounded_channel_id(channel_id)
    pilot_scope.require_channel(getattr(getattr(frappe, "session", None), "user", None), channel_id)
    try:
        return _session_owner_for_thread(channel_id)
    except frappe.PermissionError:
        user = getattr(getattr(frappe, "session", None), "user", None)
        pair = _student_and_bot(user) if isinstance(user, str) else None
        if pair is None:
            raise frappe.PermissionError("library channel is not authorized")
        raven_user, bot = pair
        channel = frappe.get_doc("Raven Channel", channel_id)
        if not _has_current_channel_access(user, raven_user, channel_id) or not _is_owned_parent_dm(channel, raven_user, bot):
            raise frappe.PermissionError("library channel is not authorized")
        return user

def reject_untrusted_library_selection_snapshot(doc, method=None) -> None:
    """Reject browser/API attempts to prefill the hidden durable snapshot field."""
    if getattr(doc, LIBRARY_SELECTION_MESSAGE_FIELD, None) not in (None, ""):
        raise frappe.PermissionError("library selection snapshot is server managed")


def prevent_library_selection_channel_state_mutation(doc, method=None) -> None:
    """Browser/API writes may never replace pending tokens or the course lock."""
    if getattr(doc, "is_new", lambda: False)():
        return
    previous_reader = getattr(doc, "get_doc_before_save", None)
    previous = previous_reader() if callable(previous_reader) else None
    if previous is None:
        return
    for field in (LIBRARY_SELECTION_TOKENS_FIELD, LIBRARY_BOUND_COURSE_FIELD, LIBRARY_CHAT_SELECTION_FIELD):
        if getattr(doc, field, None) != getattr(previous, field, None):
            raise frappe.PermissionError("library selection channel state is server managed")


def prevent_library_selection_snapshot_mutation(doc, method=None) -> None:
    """The immutable source snapshot can only be written by capture after insert."""
    if getattr(doc, "is_new", lambda: False)():
        return
    previous_reader = getattr(doc, "get_doc_before_save", None)
    previous = previous_reader() if callable(previous_reader) else None
    if previous is None:
        return
    if getattr(doc, LIBRARY_SELECTION_MESSAGE_FIELD, None) != getattr(previous, LIBRARY_SELECTION_MESSAGE_FIELD, None):
        raise frappe.PermissionError("library selection snapshot is immutable")


def capture_library_selection_for_source(source) -> dict[str, object] | None:
    """Atomically consume one batch token and persist its immutable snapshot.

    A source without the bridge token remains a normal legacy Raven send.  A
    source *with* a token must consume the exact, unexpired token owned by its
    message owner; missing/replayed/expired tokens fail the insert transaction
    rather than silently falling back to an ungrounded handoff.
    """

    existing = getattr(source, LIBRARY_SELECTION_MESSAGE_FIELD, None)
    supplied_token = getattr(source, LIBRARY_SELECTION_TOKEN_FIELD, None)
    if isinstance(existing, str) and existing:
        # A native send retry can return the already inserted source.  The
        # persisted snapshot, never its replayed token, is authoritative.
        return _decode_snapshot(existing)
    if supplied_token in (None, ""):
        return None
    if not isinstance(supplied_token, str) or not _TOKEN_RE.fullmatch(supplied_token):
        raise frappe.ValidationError("library selection token is invalid")
    source_id = getattr(source, "name", None)
    channel_id = getattr(source, "channel_id", None)
    client_id = getattr(source, "message_batch_id", None)
    owner = getattr(source, "owner", None)
    if not all(isinstance(value, str) and value for value in (source_id, channel_id, client_id, owner)):
        raise frappe.ValidationError("library selection source is invalid")
    _valid_client_id(client_id)
    require_library_selection_custom_fields()

    entries = _locked_entries(channel_id)
    now = _now()
    entry = entries.get(client_id)
    if not isinstance(entry, dict):
        _drop_expired(entries, now)
        _save_entries(channel_id, entries)
        raise frappe.ValidationError("library selection token was already used or is unavailable")
    expires_at = entry.get("expires_at")
    if not isinstance(expires_at, str):
        entries.pop(client_id, None)
        _save_entries(channel_id, entries)
        raise frappe.ValidationError("library selection token state is invalid")
    if expires_at <= _timestamp(now):
        entries.pop(client_id, None)
        _save_entries(channel_id, entries)
        raise frappe.ValidationError("library selection token expired")
    if entry.get("token") != supplied_token or entry.get("owner") != owner:
        raise frappe.PermissionError("library selection token is not authorized for this message")
    selection = _validate_selection(entry.get("selection"))
    entries.pop(client_id, None)
    snapshot = _encode_snapshot(selection)
    # Both writes participate in Raven's surrounding insert transaction.  A
    # rollback restores the pending token; a committed message has only its
    # immutable snapshot and cannot consume another selection later.
    frappe.db.set_value(
        "Raven Message", source_id,
        {LIBRARY_SELECTION_MESSAGE_FIELD: snapshot, LIBRARY_SELECTION_TOKEN_FIELD: None},
        update_modified=False,
    )
    setattr(source, LIBRARY_SELECTION_MESSAGE_FIELD, snapshot)
    setattr(source, LIBRARY_SELECTION_TOKEN_FIELD, None)
    _save_entries(channel_id, entries)
    return selection


def source_library_selection(source) -> dict[str, object] | None:
    """Read only the immutable source snapshot used for durable job acceptance."""

    value = getattr(source, LIBRARY_SELECTION_MESSAGE_FIELD, None)
    if not isinstance(value, str) or not value:
        return None
    return _decode_snapshot(value)


def bind_library_course_after_acceptance(channel_id: str, selection: dict[str, object]) -> None:
    """Persist the API-confirmed course lock for UI reloads and later prepares."""
    require_library_selection_custom_fields()
    selection = _validate_selection(selection)
    if "courses" in selection:
        # The API owns scope epochs; this is a reload preference, not authority.
        existing = frappe.db.get_value("Raven Channel", channel_id, LIBRARY_CHAT_SELECTION_FIELD, for_update=True)
        if not existing:
            frappe.db.set_value("Raven Channel", channel_id, LIBRARY_CHAT_SELECTION_FIELD,
                                _encode_snapshot(selection), update_modified=False)
        return
    course_ref = selection["course_ref"]
    current = frappe.db.get_value("Raven Channel", channel_id, LIBRARY_BOUND_COURSE_FIELD, for_update=True)
    if current not in (None, "", course_ref):
        raise frappe.ValidationError("assistant course binding conflicts with accepted library selection")
    if current != course_ref:
        frappe.db.set_value("Raven Channel", channel_id, LIBRARY_BOUND_COURSE_FIELD, course_ref, update_modified=False)


def saved_library_selection(channel_id: str) -> dict[str, object] | None:
    require_library_selection_custom_fields()
    value = frappe.db.get_value("Raven Channel", channel_id, LIBRARY_CHAT_SELECTION_FIELD)
    return _decode_snapshot(value) if value else None


def bound_library_course(channel_id: str) -> str | None:
    """Return a trusted persisted course lock, never a browser preference."""
    require_library_selection_custom_fields()
    current = frappe.db.get_value("Raven Channel", channel_id, LIBRARY_BOUND_COURSE_FIELD)
    if current in (None, ""):
        return None
    if not isinstance(current, str) or not _COURSE_REF_RE.fullmatch(current):
        raise frappe.ValidationError("assistant library course binding is invalid")
    return current


def _prepare(*, channel_id: str, client_id: str, owner: str, selection: dict[str, object]) -> str:
    require_library_selection_custom_fields()
    entries = _locked_entries(channel_id)
    now = _now()
    _drop_expired(entries, now)
    current = entries.get(client_id)
    if current is not None:
        existing = _validate_selection(current.get("selection") if isinstance(current, dict) else None)
        if existing != selection or current.get("owner") != owner:
            raise frappe.ValidationError("library selection is already prepared for this message")
        _save_entries(channel_id, entries)
        token = current.get("token") if isinstance(current, dict) else None
        if not isinstance(token, str):
            raise frappe.ValidationError("library selection state is invalid")
        return token
    if len(entries) >= _MAX_PENDING_SELECTIONS:
        raise frappe.ValidationError("too many pending library selections")
    token = str(uuid4())
    entries[client_id] = {
        "token": token,
        "expires_at": _timestamp(now + timedelta(seconds=_SELECTION_TTL_SECONDS)),
        "owner": owner,
        "selection": selection,
    }
    _save_entries(channel_id, entries)
    return token


def _locked_entries(channel_id: str) -> dict[str, dict[str, object]]:
    raw = frappe.db.get_value("Raven Channel", channel_id, LIBRARY_SELECTION_TOKENS_FIELD, for_update=True)
    if raw in (None, ""):
        return {}
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > _MAX_SELECTION_BYTES * 4:
        raise frappe.ValidationError("library selection state is invalid")
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise frappe.ValidationError("library selection state is invalid") from error
    if not isinstance(decoded, dict) or len(decoded) > _MAX_PENDING_SELECTIONS:
        raise frappe.ValidationError("library selection state is invalid")
    return decoded


def _save_entries(channel_id: str, entries: dict[str, dict[str, object]]) -> None:
    encoded = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(encoded.encode("utf-8")) > _MAX_SELECTION_BYTES * 4:
        raise frappe.ValidationError("library selection state is too large")
    frappe.db.set_value("Raven Channel", channel_id, LIBRARY_SELECTION_TOKENS_FIELD, encoded or None, update_modified=False)


def _selection_from_browser(course_ref: str | None, chapter_refs: object, private_resource_ids: object, lesson_refs: object = None) -> dict[str, object]:
    if not isinstance(course_ref, str) or not _COURSE_REF_RE.fullmatch(course_ref):
        raise frappe.ValidationError("library course selection is invalid")
    selected = {
        "course_ref": course_ref,
        "chapter_refs": _json_list(chapter_refs, "chapter_refs"),
        "private_resource_ids": _json_list(private_resource_ids, "private_resource_ids"),
    }
    if lesson_refs is not None:
        selected["lesson_refs"] = _json_list(lesson_refs, "lesson_refs")
    return _validate_selection(selected)


def _validate_selection(value: object) -> dict[str, object]:
    if isinstance(value, dict) and set(value) == {"courses"}:
        courses = value["courses"]
        if not isinstance(courses, list) or not 1 <= len(courses) <= 8:
            raise frappe.ValidationError("select one to eight courses")
        if any(not isinstance(item, dict) or "courses" in item for item in courses):
            raise frappe.ValidationError("invalid course entry")
        entries = [_validate_selection(item) for item in courses]
        if len({item["course_ref"] for item in entries}) != len(entries):
            raise frappe.ValidationError("duplicate course selection")
        selected = {"courses": sorted(entries, key=lambda item: item["course_ref"])}
        _encode_snapshot(selected)
        return selected
    if not isinstance(value, dict) or set(value) not in ({"course_ref", "chapter_refs", "private_resource_ids"}, {"course_ref", "chapter_refs", "lesson_refs", "private_resource_ids"}):
        raise frappe.ValidationError("library selection is invalid")
    course_ref = value.get("course_ref")
    chapters = value.get("chapter_refs")
    private_ids = value.get("private_resource_ids")
    if not isinstance(course_ref, str) or not _COURSE_REF_RE.fullmatch(course_ref):
        raise frappe.ValidationError("library course selection is invalid")
    if not isinstance(chapters, list) or not isinstance(private_ids, list) or len(chapters) > _MAX_SELECTION_ITEMS or len(private_ids) > _MAX_SELECTION_ITEMS:
        raise frappe.ValidationError("library selection entries are invalid")
    normalized_chapters: list[str] = []
    for chapter in chapters:
        if not isinstance(chapter, str) or not chapter or len(chapter) > 255 or _unsafe_text(chapter):
            raise frappe.ValidationError("library chapter selection is invalid")
        normalized_chapters.append(chapter)
    normalized_ids: list[str] = []
    for value_id in private_ids:
        if not isinstance(value_id, str):
            raise frappe.ValidationError("library private selection is invalid")
        try:
            normalized_ids.append(str(UUID(value_id)))
        except (ValueError, AttributeError) as error:
            raise frappe.ValidationError("library private selection is invalid") from error
    if len(set(normalized_chapters)) != len(normalized_chapters) or len(set(normalized_ids)) != len(normalized_ids):
        raise frappe.ValidationError("library selection contains duplicates")
    selected = {
        "course_ref": course_ref,
        "chapter_refs": sorted(normalized_chapters),
        "private_resource_ids": sorted(normalized_ids),
    }
    lessons = value.get("lesson_refs", [])
    if (not isinstance(lessons, list) or len(lessons) > _MAX_SELECTION_ITEMS
            or any(not isinstance(v, str) or not v or len(v) > 255 or _unsafe_text(v) for v in lessons)
            or len(set(lessons)) != len(lessons)
            or len(chapters) + len(lessons) + len(private_ids) > _MAX_SELECTION_ITEMS):
        raise frappe.ValidationError("library lesson selection is invalid")
    if lessons:
        selected["lesson_refs"] = sorted(lessons)
    _encode_snapshot(selected)
    return selected


def _json_list(value: object, field: str) -> list[object]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as error:
            raise frappe.ValidationError(f"{field} is invalid") from error
    if not isinstance(value, list):
        raise frappe.ValidationError(f"{field} is invalid")
    return value


def _encode_snapshot(selection: dict[str, object]) -> str:
    encoded = json.dumps(selection, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(encoded.encode("utf-8")) > _MAX_SELECTION_BYTES:
        raise frappe.ValidationError("library selection is too large")
    return encoded


def _decode_snapshot(value: str) -> dict[str, object]:
    if len(value.encode("utf-8")) > _MAX_SELECTION_BYTES:
        raise frappe.ValidationError("library selection is invalid")
    try:
        decoded = json.loads(value)
        if decoded == {"courses": []}:
            # Read-only recognition of the signed browser clear marker. The
            # legacy public prepare/save validators still reject empty input.
            return {"courses": []}
        return _validate_selection(decoded)
    except (TypeError, ValueError) as error:
        raise frappe.ValidationError("library selection is invalid") from error


def _drop_expired(entries: dict[str, dict[str, object]], now: datetime) -> None:
    cutoff = _timestamp(now)
    for client_id, entry in tuple(entries.items()):
        if not _CLIENT_ID_RE.fullmatch(client_id) or not isinstance(entry, dict) or not isinstance(entry.get("expires_at"), str) or entry["expires_at"] <= cutoff:
            entries.pop(client_id, None)


def _valid_client_id(value: str) -> None:
    if not isinstance(value, str) or not _CLIENT_ID_RE.fullmatch(value):
        raise frappe.ValidationError("library message client ID is invalid")


def _bounded_channel_id(value: str) -> None:
    if not isinstance(value, str) or not value or len(value) > 255 or _unsafe_text(value):
        raise frappe.ValidationError("Raven channel is invalid")


def _unsafe_text(value: str) -> bool:
    return any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _now() -> datetime:
    return datetime.now(timezone.utc)
