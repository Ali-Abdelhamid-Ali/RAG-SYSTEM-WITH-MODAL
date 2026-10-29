"""Signed Raven evidence reader for the configured FastAPI service.

The methods remain routable by Frappe but reject browser traffic: each request
needs a purpose-bound ``native-read`` service signature and the same fresh
student/bot/thread proof as the handoff path before returning plain text.
"""

from __future__ import annotations

from . import lms_policy, pilot_scope

from datetime import UTC, datetime
from base64 import b64encode
from hashlib import sha256
from html import unescape
import logging
import os
from urllib.parse import unquote
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe

from .events import _authorized_thread_bot, _require_callback_request, _text
from .lms_read import LmsEnrollmentBoundExceeded, enrolled_live_lms_courses
from .lms_access import CONTRACT_VERSION as LMS_ACCESS_CONTRACT, require_access_contract
from .service_auth import service_purpose

_MAX_HISTORY = 100
# The identity contract's bounds, matching the consuming client exactly.  The
# identity ceiling is the ERP key length the API stores; the list ceilings are
# the caller's declared limits, above which a response is a broken dependency
# rather than a very busy student.
_MAX_IDENTITY_LENGTH = 140
_MAX_IDENTITY_ROLES = 64
_MAX_IDENTITY_COURSES = 512
# The dropped-name warning (B1b) fires on every identity read while a bad
# ``LMS Enrollment`` row exists, i.e. on almost every question.  It is logged
# once per distinct count per worker process per interval instead, so the
# university's bench logs carry the signal without the noise.
_DROPPED_WARNING_INTERVAL_SECONDS = 3600.0
_DROPPED_WARNING_MAX_TRACKED = 64
_dropped_warning_last: dict[int, float] = {}
_MAX_NATIVE_IMAGE_BYTES = 10 * 1024 * 1024
_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})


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
def resolve_native_image_reference(
    *, owner_user_id: str, channel_id: str, question_message_id: str,
    question_source_revision: int, attachment_id: str,
) -> dict:
    """Return only immutable server-verified metadata for one question image.

    The signed FastAPI service calls this before durable job acceptance.  The
    returned handle is opaque and has no browser URL or image bytes.
    """

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    reference, _content = _verified_native_image(
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        question_message_id=question_message_id,
        question_source_revision=question_source_revision,
        attachment_id=attachment_id,
    )
    return {"attachment": reference}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def read_native_image(
    *, owner_user_id: str, channel_id: str, question_message_id: str,
    question_source_revision: int, attachment_id: str, server_handle: str,
    media_type: str, byte_size: int, sha256: str,
) -> dict:
    """Re-prove an accepted image and return bytes only to the worker reader.

    All caller metadata is checked again against the current private File
    record and its bytes.  This endpoint is never browser-authorized.
    """

    _require_callback_request(
        purpose=service_purpose("native-read"), owner_user_id=owner_user_id, channel_id=channel_id,
    )
    reference, content = _verified_native_image(
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        question_message_id=question_message_id,
        question_source_revision=question_source_revision,
        attachment_id=attachment_id,
    )
    expected = {
        "server_handle": _identifier(server_handle, "image handle"),
        "media_type": media_type,
        "byte_size": _image_size(byte_size),
        "sha256": _image_digest(sha256),
    }
    if any(reference[key] != value for key, value in expected.items()):
        raise frappe.PermissionError("Raven native image evidence changed")
    return {"attachment": reference, "content_base64": b64encode(content).decode("ascii")}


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


@frappe.whitelist(allow_guest=True, methods=["POST"])
@pilot_scope.request_boundary
def library_identity(*, owner_user_id: str, lms_access_contract: str | None = None) -> dict:
    """Return the university's own answer about one identity, and nothing else.

    This is the whole of the identity boundary.  The assistant's tables moved
    into a database we own and the fourteen foreign keys into ``tabUser`` were
    removed, so nothing on the API side reads the university's schema any
    more.  What replaces those reads is this method: ``tabUser``,
    ``tabHas Role``, ``tabStudent``, ``tabProgram Enrollment`` and
    ``tabProgram Enrollment Course`` are read **through the Frappe ORM inside
    the university's own bench**, exactly as the six methods above read
    channels and messages.  That is a read inside their own application, not a
    cross-database read from ours, and it is the point of the move.

    What this method deliberately does **not** do:

    * It does not compute ``course_ref``.  ``course_source_ids`` are Raven's
      own course identifiers.  Our canonical reference format and the
      ``rag_library_nodes`` catalogue it is derived from stay on our side;
      computing a reference here would make the bridge depend on our schema
      and undo the separation this method exists to create.
    * It does not apply our role or enrolment *policy*.  Which roles grant
      what, and whether an empty enrolment is a denial, are our decisions.  An
      enabled user with no ``Student`` record gets a complete body with
      ``has_student_record: false`` and no programme courses. LMS evidence
      is independent, and the caller applies its student-membership policy.
    * It does not log an identity or a name, and no identity appears in any
      message it raises.  An identity method handles precisely the data that
      must never reach a log line or a metric label.  Its one log line is the
      bare count of LMS enrolments left out for a course name outside the
      contract (B1b).

    Unknown and disabled are the same answer -- a denial with no body at all.
    They are not distinguished, because a distinguishable "no such user"
    response would make this method an existence oracle for anything holding
    the read key.
    """

    _require_callback_request(
        purpose=service_purpose("native-read"),
        owner_user_id=owner_user_id,
        channel_id=None,
        # No channel exists for identity resolution.  The owner claim is still
        # required and still compared; see ``verify_frappe_request``.
        require_channel_claim=False,
        allow_pilot_discovery=True,
    )
    require_access_contract(lms_access_contract)
    owner = _identity(owner_user_id)
    if not _user_is_enabled(owner):
        raise frappe.PermissionError("Raven library identity is not authorized")
    roles = _bounded_values(
        # ``frappe.get_all`` is the permission-independent reader; this method
        # runs as Guest behind a service signature, so a permission-checked
        # read would return nothing at all.
        frappe.get_all(
            "Has Role",
            filters={"parent": owner, "parenttype": "User"},
            pluck="role",
            order_by="role asc",
            limit_page_length=_MAX_IDENTITY_ROLES + 1,
        ),
        limit=_MAX_IDENTITY_ROLES,
        label="role",
    )
    student = _student_record(owner)
    if pilot_scope.enabled():
        current = pilot_scope.scope(discovery=True)
        courses = enrolled_live_lms_courses(owner, limit=_MAX_IDENTITY_COURSES)[0] if current["phase"] == "discovery" else ([current["course"]] if lms_policy.visible("LMS Course", current["course"]) else [])
        return {"lms_access_contract": LMS_ACCESS_CONTRACT, "owner_user_id": owner, "enabled": True, "has_student_record": student is not None, "roles": roles, "program": None, "course_source_ids": [], "lms_course_ids": courses}
    enrollment = _submitted_enrollment(student) if student is not None else None
    program = None
    course_source_ids: list[str] = []
    if enrollment is not None:
        raw_program = enrollment.get("program")
        program = _identity_text(raw_program, "program") if raw_program else None
        course_source_ids = _bounded_values(
            frappe.get_all(
                "Program Enrollment Course",
                filters={"parent": enrollment.get("name"), "parenttype": "Program Enrollment"},
                pluck="course",
                order_by="course asc",
                limit_page_length=_MAX_IDENTITY_COURSES + 1,
            ),
            limit=_MAX_IDENTITY_COURSES,
            label="course",
        )
    # ``LMS Enrollment`` courses (M13 T5), live ones only: an unpublished or
    # upcoming course is one no student can open.  Additive: the API ignores
    # an unknown key, so an older API keeps reading the fields above.
    #
    # Isolated on purpose (decision, B1 review): an LMS read that fails --
    # an LMS without the ``upcoming`` column, a malformed course name, a
    # database error -- omits ``lms_course_ids`` instead of failing the whole
    # body, so the Education sources above stay available.  The absent key is
    # the signal: the API grants no LMS source without the list, so this is
    # still fail-closed for the LMS.  More enrolments than the bound is not a
    # read failure but a broken contract, and refuses like every other list.
    #
    # A single enrolment whose course name is outside the contract's
    # ``LmsName`` (B1b) is left out by ``enrolled_live_lms_courses`` instead
    # of omitting the whole list; only how many were left out is logged,
    # never a name or the identity.
    lms_course_ids: list[str] | None
    try:
        live_lms_courses, dropped_lms_courses = enrolled_live_lms_courses(owner, limit=_MAX_IDENTITY_COURSES)
        lms_course_ids = _bounded_values(live_lms_courses, limit=_MAX_IDENTITY_COURSES, label="lms course")
    except LmsEnrollmentBoundExceeded:
        raise
    except Exception:  # noqa: BLE001 -- see above; nothing is logged, by design
        lms_course_ids = None
    else:
        if dropped_lms_courses and _dropped_warning_due(dropped_lms_courses):
            _logger().warning(
                "raven_library_identity_lms_course_ids_dropped count=%d", dropped_lms_courses
            )
    identity = {
        "lms_access_contract": LMS_ACCESS_CONTRACT,
        # Echoed byte-for-byte.  The caller compares this against the identity
        # it asked about, which is now the only structural check left after
        # the foreign key was dropped.
        "owner_user_id": owner,
        # Always true in a body that exists; a disabled identity was denied
        # above rather than reported as a field.
        "enabled": True,
        "has_student_record": student is not None,
        "roles": roles,
        "program": program,
        "course_source_ids": course_source_ids,
    }
    if lms_course_ids is not None:
        identity["lms_course_ids"] = lms_course_ids
    return identity


def _dropped_warning_due(count: int, *, now: float | None = None) -> bool:
    """True when the dropped-name warning for ``count`` should be logged now.

    Process-local and keyed only by the count (never an identity), so a
    change in how many names are dropped is still reported at once.
    """

    moment = time.monotonic() if now is None else now
    last = _dropped_warning_last.get(count)
    if last is not None and moment - last < _DROPPED_WARNING_INTERVAL_SECONDS:
        return False
    if count not in _dropped_warning_last and len(_dropped_warning_last) >= _DROPPED_WARNING_MAX_TRACKED:
        _dropped_warning_last.clear()
    _dropped_warning_last[count] = moment
    return True


def _logger() -> logging.Logger:
    # A count is the only thing this logger is ever given (B1b): no identity,
    # course name or message text.
    return logging.getLogger("raven_chat_bridge.native_reader")


def _user_is_enabled(owner: str) -> bool:
    """Read ``tabUser.enabled`` for one identity through the Frappe ORM."""

    value = frappe.db.get_value("User", owner, "enabled")
    if isinstance(value, bool):
        return value
    # Frappe persists a Check field as 0/1.  Anything else -- including the
    # ``None`` of an unknown user -- is not an enabled identity.
    return isinstance(value, int) and value == 1


def _student_record(owner: str) -> str | None:
    """Keep Student membership separate from submitted programme enrolment."""
    students = frappe.get_all(
        "Student", filters={"user": owner}, pluck="name", order_by="name asc", limit_page_length=2
    )
    if not isinstance(students, list) or not students:
        return None
    if len(students) > 1:
        # Two Student records for one login is an ambiguous answer, and this
        # method must not pick one of them silently.
        raise frappe.ValidationError("Raven library identity student record is ambiguous")
    return _identity_text(students[0], "student")


def _submitted_enrollment(student: str):
    """Return the newest submitted enrolment for one Education Student."""
    rows = frappe.get_all(
        "Program Enrollment",
        filters={"student": student, "docstatus": 1},
        fields=["name", "program"],
        order_by="enrollment_date desc, creation desc",
        limit_page_length=1,
    )
    if not isinstance(rows, list) or not rows:
        return None
    return rows[0]


def _identity(value) -> str:
    """Validate the one request parameter, and never echo it.

    The value is returned unchanged rather than normalized: the response
    echoes it byte-for-byte, so stripping whitespace here would answer a
    question that was not asked.  Surrounding whitespace is therefore
    *rejected*, which is also the stored-identity rule on the API side --
    ``utf8mb4_unicode_ci`` ignores trailing spaces, so ``"student "`` and
    ``"student"`` are one row to every index and two different strings to
    Python.
    """

    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_IDENTITY_LENGTH
        or value != value.strip()
        or any(
            ord(character) < 32 or ord(character) == 127 or 0xD800 <= ord(character) <= 0xDFFF
            for character in value
        )
    ):
        # No value, and no fragment of one, reaches this message.
        raise frappe.ValidationError("Raven library identity is invalid")
    return value


def _identity_text(value, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or value != value.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise frappe.ValidationError(f"Raven library identity {label} value is invalid")
    return value


def _bounded_values(values, *, limit: int, label: str) -> list[str]:
    """Return a sorted, de-duplicated, bounded list, or refuse to assert one.

    The ceiling is the consuming client's own declared bound.  Truncating to
    fit would silently drop a role or a course the caller's policy depends on
    and could turn a moderator into a denial with no signal anywhere;
    refusing reports a dependency whose contract broke, which is what
    exceeding the bound actually is, and reaches the same outcome the client
    would reach by rejecting an over-long list itself.
    """

    if not isinstance(values, list):
        raise frappe.ValidationError(f"Raven library identity {label} source is unavailable")
    unique = sorted({_identity_text(value, label) for value in values})
    if len(unique) > limit:
        raise frappe.ValidationError(f"Raven library identity {label} count exceeds its bound")
    return unique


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
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= 2_147_483_647:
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


def _verified_native_image(
    *, owner_user_id: str, channel_id: str, question_message_id: str,
    question_source_revision: int, attachment_id: str,
) -> tuple[dict, bytes]:
    """Verify one Image message belongs to the exact accepted Text question."""

    question, bot, channel = _verified_source(
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        message_id=question_message_id,
        expected_role="user",
    )
    if _revision(getattr(question, "rag_chat_source_revision", 0)) != _revision(question_source_revision):
        raise frappe.PermissionError("Raven native image question revision changed")
    attachment_id = _identifier(attachment_id, "image attachment")
    image = frappe.get_doc("Raven Message", attachment_id)
    if not _is_valid_image_message(image, owner=owner_user_id, channel=channel, bot=bot, question=question):
        raise frappe.PermissionError("Raven native image is not authorized")
    file_url = _identifier(getattr(image, "file", None), "image file")
    if not file_url.startswith("/private/files/") or ".." in unquote(file_url).split("/"):
        raise frappe.PermissionError("Raven native image file is not authorized")
    # file_url is nonunique after Frappe deduplication. Select the exact
    # private owner/message link, then recheck the document with Python equality.
    rows = frappe.get_all("File", filters={"file_url": file_url, "owner": owner_user_id,
        "is_private": 1, "attached_to_doctype": "Raven Message", "attached_to_name": attachment_id},
        fields=["name"], or_filters=[["attached_to_field", "is", "not set"], ["attached_to_field", "=", "file"]],
        order_by="name asc", limit=3)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2:
        raise frappe.PermissionError("Raven native image file is not authorized")
    candidates = []
    for row in rows:
        doc = frappe.get_doc("File", _identifier(row.get("name"), "image handle"))
        if (getattr(doc, "file_url", None) == file_url
                and getattr(doc, "owner", None) == owner_user_id
                and getattr(doc, "is_private", None) == 1
                and not getattr(doc, "is_folder", False)
                and getattr(doc, "attached_to_doctype", None) == "Raven Message"
                and getattr(doc, "attached_to_name", None) == attachment_id
                and getattr(doc, "attached_to_field", None) in {None, "file"}):
            candidates.append(doc)
    if len(candidates) != 1:
        raise frappe.PermissionError("Raven native image file is not authorized")
    file_doc = candidates[0]
    raw_path = file_doc.get_full_path()
    if not isinstance(raw_path, str):
        raise frappe.ValidationError("Raven native image path is invalid")
    path = os.path.realpath(raw_path)
    root = os.path.realpath(frappe.get_site_path("private", "files"))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        raise frappe.PermissionError("Raven native image file is not authorized")
    with open(path, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not 1 <= before.st_size <= _MAX_NATIVE_IMAGE_BYTES:
            raise frappe.ValidationError("Raven native image content is invalid")
        content = handle.read(_MAX_NATIVE_IMAGE_BYTES + 1)
        after = os.fstat(handle.fileno())
        if (not 1 <= len(content) <= _MAX_NATIVE_IMAGE_BYTES or len(content) != before.st_size
                or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise frappe.ValidationError("Raven native image content changed")
    media_type = _image_media_type(content)
    handle = _identifier(getattr(file_doc, "name", None), "image handle")
    return {
        "attachment_id": attachment_id,
        "source_message_id": question.name,
        "source_revision": _revision(question_source_revision),
        "server_handle": handle,
        "media_type": media_type,
        "byte_size": len(content),
        "sha256": sha256(content).hexdigest(),
    }, content


def _is_valid_image_message(image, *, owner: str, channel, bot, question) -> bool:
    if (
        getattr(image, "owner", None) != owner
        # A first question may live in the parent DM that owns a new Raven AI
        # thread.  The verified question has already proven that special root
        # relation; require the image to use that *same* source channel rather
        # than broadening acceptance to arbitrary parent-DM attachments.
        or getattr(image, "channel_id", None) != getattr(question, "channel_id", None)
        or bool(getattr(image, "is_bot_message", False))
        or getattr(image, "bot", None) not in {None, ""}
        or str(getattr(image, "message_type", "")).casefold() != "image"
    ):
        return False
    question_batch = getattr(question, "message_batch_id", None)
    image_batch = getattr(image, "message_batch_id", None)
    return isinstance(question_batch, str) and bool(question_batch) and image_batch == question_batch


def _revision(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise frappe.ValidationError("Raven native image source revision is invalid")
    return value


def _image_size(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_NATIVE_IMAGE_BYTES:
        raise frappe.ValidationError("Raven native image size is invalid")
    return value


def _image_digest(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise frappe.ValidationError("Raven native image digest is invalid")
    return value


def _image_media_type(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise frappe.ValidationError("Raven native image type is unsupported")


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
