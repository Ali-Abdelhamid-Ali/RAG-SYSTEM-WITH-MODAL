"""Signed reads of the university's LMS for the API (contract ``lms-read-v1``).

Three whitelisted methods answer the API's LMS sync, the same way
``native_reader.library_identity`` answers identity: Frappe ORM reads inside
the university's own bench, behind an RFC 9421 ``native-read`` signature.
Nothing here writes, logs or emits a metric.

* ``lms_catalog`` -- one bounded page of the published LMS tree (courses,
  chapters, lessons) with the real order and a digest per node.
* ``lms_lesson_content`` -- one lesson's student body and the metadata of the
  attachments the LMS itself shows a student.
* ``lms_file`` -- one bounded byte range of one such attachment, as a raw
  binary download read from disk with a seek (never ``File.get_content()``).

The wire shape is ``scr/integrations/lms_contract.py``.  The bridge cannot
import ``scr``, so the constants and patterns below are copies, and
``test_lms_read.py`` pins them to the contract module and every answer to the
committed JSON Schema under ``test/contracts/lms/``.

Who may call
------------
No student is involved, so the owner claim is one dedicated service principal
(the contract's decision): ``raven_chat_bridge_lms_sync_principal`` in
``site_config.json``, of the form ``LMS_SYNC_PRINCIPAL_PATTERN``.  Each method
refuses with the same no-body denial, before any LMS read, when the key is
unset or malformed, when ``owner_user_id`` differs from it, when the signature
is not an owner-only ``native-read`` signature for that exact claim, or when a
``User`` with that name exists (the identity spaces stay disjoint).

What a student can see is what is readable
------------------------------------------
* A course is live when ``published=1`` and ``upcoming`` is not set.  An
  upcoming course is listed in the LMS catalogue but no student can open it,
  so it is reported exactly like an unpublished one: its course node alone,
  ``published=False``, so the API withdraws whatever it had indexed.  Such a
  node carries its ``name`` as its title (a draft's title stays at the
  university) and a digest over ``name`` and ``published`` only.
* A chapter is listed only through its course's ``Chapter Reference`` row and
  a lesson only through its chapter's ``Lesson Reference`` row; the row's
  ``idx`` is ``sort_order`` and is inside the digest, because the LMS reorders
  with ``frappe.db.set_value`` on the child row and fires no doc event.  A
  lesson the LMS deleted the reference of first is not listed.  SCORM chapters
  and lessons carry no text and are not listed.
* The body is ``content`` (EditorJS) whenever it has blocks, else the legacy
  ``body``: the field the student sees, never both.
* Attachments are the union the LMS itself resolves for a student: ``File``
  rows attached to the lesson's student fields (``content``, ``body``),
  EditorJS ``upload`` blocks, and ``/files/...``/``/private/files/...`` links
  in the displayed field (HTML-unescaped, quoted values whole).  A Desk
  sidebar attachment (no ``attached_to_field``) and anything attached to
  ``instructor_content`` or ``instructor_notes`` are the instructor's and are
  never listed, not even when the body links them; neither instructor field
  is ever read.  Only pdf, pptx, docx and txt are listed (decision ق-J:
  images and video are deferred), judged on both ``file_name`` and the
  ``file_url`` the bytes come from; remote files, folders and files over
  ``min(MAX_LMS_FILE_BYTES, the site's max_file_size)`` are not.

Integrity of the bytes
----------------------
``lms_lesson_content`` hashes listed attachments within a shared 50 MiB budget.
``digest_file`` prioritizes one listed attachment on a fresh request, so a file
past the shared budget can obtain its digest without increasing the budget.
Every ``lms_file`` request requires ``expected_digest`` and ``expected_size``.
The bridge hashes the entire bounded file and captures the range in the same
pass on one descriptor, checks before/after descriptor stats, and refuses a
changed size or SHA-256. The API also verifies the final assembled digest.
No bytes are accepted without a whole-file version binding.

"""

from __future__ import annotations

from . import lms_placement, lms_policy, pilot_scope

import hashlib
import hmac
import json
import os
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime
from html import escape, unescape
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe

from .events import _require_callback_request
from .service_auth import service_purpose

# --- copies of scr/integrations/lms_contract.py (pinned by test_lms_read) ---
LMS_READ_CONTRACT_VERSION = "lms-read-v1"
MAX_CATALOG_PAGE_ITEMS = 500
MAX_LESSON_BODY_BYTES = 512 * 1024
MAX_LMS_FILE_BYTES = 50 * 1024 * 1024
MAX_LMS_FILE_CHUNK_BYTES = 8 * 1024 * 1024
MAX_LESSON_ATTACHMENTS = 64
MAX_LMS_COURSE_IDS = 512
MAX_LMS_PROGRAMS = 256
MAX_LMS_NAME_LENGTH = 140
MAX_LMS_TITLE_LENGTH = 512
MAX_LMS_FILE_NAME_LENGTH = 255
MAX_LMS_SORT_ORDER = 1_000_000
MAX_CURSOR_LENGTH = 512
LMS_FILE_CONTENT_TYPES: dict[str, str] = {
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}
LMS_SYNC_PRINCIPAL_PATTERN = r"^[a-z0-9][a-z0-9-]{2,62}@service\.invalid$"
_CONTROL = (
    r"\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
)
_TEXT_PATTERN = rf"^[^\s{_CONTROL}](?:[^{_CONTROL}]*[^\s{_CONTROL}])?$"
_FILE_NAME_PATTERN = rf"^[^\s{_CONTROL}/\\](?:[^{_CONTROL}/\\]*[^\s{_CONTROL}/\\])?$"
_CURSOR_PATTERN = rf"^[A-Za-z0-9_.~-]{{1,{MAX_CURSOR_LENGTH}}}$"
# ---------------------------------------------------------------------------

LMS_SYNC_PRINCIPAL_CONF = "raven_chat_bridge_lms_sync_principal"
# Frappe's own fallback when neither System Settings nor site_config sets one.
_FRAPPE_DEFAULT_MAX_FILE_BYTES = 25 * 1024 * 1024
_KINDS = (("LMS Course", "course"), ("Course Chapter", "chapter"), ("Course Lesson", "lesson"))
_SCAN_FIELDS = {
    "LMS Course": ["name", "title", "published", "upcoming", "modified"],
    "Course Chapter": ["name", "title", "course", "is_scorm_package", "modified"],
    "Course Lesson": ["name", "title", "chapter", "course", "is_scorm_package", "modified"],
}
# Never ``instructor_content`` or ``instructor_notes``: the LMS withholds them
# from students (``lms/lms/permissions.py`` ``INSTRUCTOR_FIELDS``).
_LESSON_CONTENT_FIELDS = ["name", "chapter", "course", "is_scorm_package", "modified", "content", "body"]
_STUDENT_ATTACHMENT_FIELDS = ("content", "body")
_FILE_FIELDS = [
    "name", "file_name", "file_url", "is_folder", "is_private", "modified",
    "attached_to_doctype", "attached_to_name", "attached_to_field",
]
# Education links an LMS course from its own ``Course`` through a Custom Field
# whose name differs between sites; neither exists in Education's code.
_EDUCATION_LINK_FIELDS = ("lms_course", "custom_lms_course")
_MAX_DIRECT_FILE_ROWS = 1_000
_MAX_LINKED_LESSONS = 50
# Bytes ``lms_lesson_content`` may hash per request for ``LmsAttachment.digest``
# (one largest-allowed file): bounded work in a gunicorn worker on the
# university's bench, while most lessons get a digest for every file.
_DIGEST_BUDGET_BYTES = MAX_LMS_FILE_BYTES
_FILE_URL = re.compile(r"(?<![\w.~%-])(/(?:private/)?files/[^\s\"'<>\[\]{}\\|^`]+)")
_QUOTED_FILE_URL = re.compile(r"[\"'](/(?:private/)?files/[^\"'<>\n]+)[\"']")
_HTML_BODY = re.compile(r"^\s*<(?:p|div|h[1-6]|ul|ol|table|section|article|span|br|figure|blockquote)\b", re.IGNORECASE)


# --- the three whitelisted methods ----------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@pilot_scope.request_boundary
def lms_catalog(*, owner_user_id: str, cursor: str | None = None, limit: int | None = None) -> dict:
    """Return one page of the published LMS tree (``LmsCatalogPage``).

    Courses come first, then chapters, then lessons, each in ``name`` order,
    read with a keyset on ``name`` so a write between two pages cannot shift
    a row past the cursor.  ``limit`` only narrows the page (operators and
    tests); the API's contract body never sends it.
    """

    _require_lms_principal(owner_user_id)
    page_size = _page_size(limit)
    rank, after = _parse_cursor(cursor)
    context = _Tree()
    items: list[dict] = []
    while rank < len(_KINDS):
        doctype, kind = _KINDS[rank]
        rows = _scan(doctype, after)
        if not rows:
            rank, after = rank + 1, None
            continue
        context.prepare(kind, rows)
        for row in rows:
            after = _name(row.get("name"))
            node = context.node(kind, row)
            if node is not None:
                items.append(node)
                if len(items) == page_size:
                    return _catalog_page(items, _encode_cursor(rank, after))
        if len(rows) < MAX_CATALOG_PAGE_ITEMS:
            rank, after = rank + 1, None
    return _catalog_page(items, None)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@pilot_scope.request_boundary
def lms_lesson_content(*, owner_user_id: str, lesson: str, digest_file: str | None = None) -> dict:
    """Return one lesson's student body and indexable attachments (``LmsLessonContent``)."""

    _require_lms_principal(owner_user_id)
    row, chapter, course = _readable_lesson(_request_name(lesson))
    body_format, body = _lesson_body(row)
    encoded = body.encode("utf-8")
    if len(encoded) > MAX_LESSON_BODY_BYTES:
        raise frappe.ValidationError("Raven LMS lesson body exceeds its bound")
    attachments = [public for public, _path in _lesson_attachments(row, digests=True, digest_file=_request_name(digest_file) if digest_file is not None else None)]
    return {
        "contract_version": LMS_READ_CONTRACT_VERSION,
        "lesson": row["name"],
        "course": course,
        "chapter": chapter,
        "modified": _rfc3339(_utc(row.get("modified"))),
        "body_html": body,
        "body_format": body_format,
        "body_digest": hashlib.sha256(encoded).hexdigest(),
        "attachments": attachments,
    }


@frappe.whitelist(allow_guest=True, methods=["POST"])
@pilot_scope.request_boundary
def lms_file(*, owner_user_id: str, file: str, offset: int, length: int,
             expected_digest: str, expected_size: int) -> None:
    """Answer ``[offset, offset + length)`` of one listed attachment as raw bytes.

    The file must be a listed attachment of a lesson a student can open,
    checked by building that lesson's attachment list exactly as
    ``lms_lesson_content`` does.  The bytes are read from disk with a seek and
    one bounded read; the range is clipped at the end of the file and an
    offset at or past the end is refused.
    """

    _require_lms_principal(owner_user_id)
    name = _request_name(file)
    start, size = _range(offset, length)
    if (not isinstance(expected_digest, str) or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
            or isinstance(expected_size, bool) or not isinstance(expected_size, int)
            or not 1 <= expected_size <= _file_cap()):
        raise frappe.ValidationError("Raven LMS expected file version is required")
    path = _authorized_file_path(name)
    with open(path, "rb") as handle:
        before = os.fstat(handle.fileno())
        if start >= expected_size:
            raise frappe.ValidationError("Raven LMS file range is invalid")
        if before.st_size != expected_size:
            raise frappe.ValidationError("Raven LMS file version changed; refresh the lesson listing")
        # Hash and capture the requested range from the same bounded pass and
        # descriptor. A seek after hashing could read a different in-place edit.
        digest = hashlib.sha256()
        data = bytearray()
        position = 0
        while position < expected_size:
            chunk = handle.read(min(1024 * 1024, expected_size - position))
            if not chunk:
                break
            digest.update(chunk)
            left, right = max(start, position), min(start + size, position + len(chunk))
            if right > left:
                data.extend(chunk[left - position:right - position])
            position += len(chunk)
        after = os.fstat(handle.fileno())
        if (position != expected_size or _file_stamp(before) != _file_stamp(after)
                or not hmac.compare_digest(digest.hexdigest(), expected_digest)):
            raise frappe.ValidationError("Raven LMS file version changed; refresh the lesson listing")
        data = bytes(data)
    response = frappe.local.response
    response["type"] = "download"
    # A fixed name: the File's own name never reaches a response header.
    response["filename"] = "lms-file.bin"
    response["content_type"] = "application/octet-stream"
    response["filecontent"] = data


# --- the identity extension (T5) ------------------------------------------


class LmsEnrollmentBoundExceeded(frappe.ValidationError):
    """More ``LMS Enrollment`` rows than the identity bound: a refusal, never omitted."""



def enrolled_live_lms_courses(owner: str, *, limit: int) -> tuple[list[str], int]:
    """The live ``LMS Course`` names ``owner`` holds an ``LMS Enrollment`` in.

    Returns ``(names, dropped)``.  ``names`` is sorted, unique, and every one
    is a contract ``LmsName`` (``_is_name``: at most ``MAX_LMS_NAME_LENGTH``
    characters, ``_TEXT_PATTERN`` -- no control or format character, no
    surrounding whitespace), so the list always validates against
    ``LmsIdentityExtension``.  ``dropped`` counts the enrolment rows whose
    course is not such a name (or is empty): those rows are left out rather
    than failing the whole list (decision, B1b), because no ``LmsName`` can
    ever be granted for them anyway.  The caller records the count; no name
    is returned or raised for them.

    An empty list when the LMS is not installed on the site.  More enrolments
    than ``limit`` is refused, like every other identity list: truncating
    would drop a course the caller's policy depends on.  The bound counts the
    raw rows, before anything is dropped, so a site cannot pass it by holding
    malformed rows.
    """

    if not _doctype_installed("LMS Enrollment"):
        return [], 0
    if pilot_scope.enabled():
        pilot_scope.require_identity(owner, discovery=True)
        found = frappe.get_all("LMS Enrollment", filters={"member": owner}, fields=["member", "course"], order_by="course asc", limit=limit + 1)
        if not isinstance(found, list) or len(found) > limit:
            raise LmsEnrollmentBoundExceeded("Raven library identity lms course count exceeds its bound")
        rows = [row.get("course") for row in found if row.get("member") == owner]
    else:
        rows = frappe.get_all(
            "LMS Enrollment", filters={"member": owner}, pluck="course", order_by="course asc", limit=limit + 1,
        )
    if not isinstance(rows, list):
        raise frappe.ValidationError("Raven library identity lms course source is unavailable")
    if len(rows) > limit:
        raise LmsEnrollmentBoundExceeded("Raven library identity lms course count exceeds its bound")
    valid = [value for value in rows if _is_name(value)]
    names = sorted(set(valid))
    live = _course_states(names)
    return [name for name in names if live.get(name) is True], len(rows) - len(valid)


# --- authorization --------------------------------------------------------


def _require_lms_principal(owner_user_id) -> str:
    configured = frappe.conf.get(LMS_SYNC_PRINCIPAL_CONF)
    # Both sides are checked against the ASCII-only pattern before any
    # encoding, so a lone surrogate or any other odd claim is the same denial
    # rather than a ``UnicodeEncodeError``.
    if (
        not _is_principal(configured)
        or not _is_principal(owner_user_id)
        or not hmac.compare_digest(owner_user_id.encode("ascii"), configured.encode("ascii"))
    ):
        _deny()
    _require_callback_request(
        purpose=service_purpose("native-read"),
        owner_user_id=owner_user_id,
        channel_id=None,
        # No channel and no student: the owner claim is the service principal.
        require_channel_claim=False,
    )
    # A real user with the principal's name would make one string two
    # identities.  The lookup runs in SQL, so the site collation's case and
    # PAD SPACE rules apply exactly as they would to that user.
    if frappe.db.exists("User", configured):
        try:
            frappe.log_error(
                title="Raven LMS sync principal collision",
                message="A User conflicts with the configured service principal; LMS sync is refused.",
            )
        except Exception:  # noqa: BLE001 -- logging must never weaken the denial
            pass
        _deny()
    return configured


def _is_principal(value) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_LMS_NAME_LENGTH
        and re.fullmatch(LMS_SYNC_PRINCIPAL_PATTERN, value) is not None
    )


def _deny():
    # One message for every refusal: no answer distinguishes a missing key,
    # a wrong claim, a draft course or an unknown lesson.
    raise frappe.PermissionError("Raven LMS read is not authorized")


# --- the tree -------------------------------------------------------------


class _Tree:
    """Batch-loaded publication facts for one request.

    A chapter is readable when its own course lists it in ``Chapter
    Reference`` and that course is live; a lesson when its own chapter lists
    it in ``Lesson Reference`` and that chapter is readable.
    """

    def __init__(self) -> None:
        self.courses: dict[str, bool] = {}
        self.chapters: dict[str, dict | None] = {}
        self.chapter_order: dict[str, int | None] = {}
        self.lesson_refs: dict[str, list[tuple[str, int]]] = {}
        self.links: dict[str, tuple[str | None, list[str]]] = {}

    def prepare(self, kind: str, rows: list) -> None:
        names = [_name(row.get("name")) for row in rows]
        if kind == "course":
            for row in rows:
                self.courses[row["name"]] = _is_live(row)
            self.links.update(_education_links([name for name in names if self.courses.get(name)]))
        elif kind == "chapter":
            self._load_chapters(rows)
        else:
            self._load_lessons(rows)

    def node(self, kind: str, row) -> dict | None:
        if kind == "course":
            live = self.courses[row["name"]]
            education_course, programs = self.links.get(row["name"], (None, [])) if live else (None, [])
            return _node(
                "LMS Course", "course", row, parent=None, sort_order=0, published=live,
                education_course=education_course, programs=programs,
            )
        if kind == "chapter":
            order = self.chapter_order.get(row["name"])
            if order is None or not lms_policy.visible("Course Chapter", row["name"]):
                return None
            return _node("Course Chapter", "chapter", row, parent=_name(row.get("course")), sort_order=order)
        placed = self.lesson_place(row)
        if placed is None:
            return None
        chapter, order, _course = placed
        return _node("Course Lesson", "lesson", row, parent=chapter, sort_order=order)

    def lesson_place(self, row) -> tuple[str, int, str] | None:
        """Return ``(chapter, idx, course)`` for a readable lesson, else ``None``."""

        place = lms_placement.lesson_place(
            row, chapters=self.chapters, chapter_order=self.chapter_order,
            references=self.lesson_refs,
        )
        if place is None or not lms_policy.visible("Course Lesson", row["name"]) or not lms_policy.visible("Course Chapter", place[0]):
            return None
        return place

    def _load_chapters(self, rows: list) -> None:
        fresh = [row for row in rows if row["name"] not in self.chapters]
        for row in fresh:
            course = row.get("course")
            self.chapters[row["name"]] = {
                "course": course if isinstance(course, str) and course else None,
                "scorm": _flag(row.get("is_scorm_package")),
            }
        self._load_courses([info["course"] for info in self.chapters.values() if info and info["course"]])
        names = [row["name"] for row in fresh]
        references: dict[str, list[tuple[str, int]]] = {}
        for ref in _get_all_in(
            "Chapter Reference", "chapter", names,
            fields=["parent", "chapter", "idx"],
            extra={"parenttype": "LMS Course", "parentfield": "chapters"},
        ):
            references.setdefault(ref.get("chapter"), []).append((ref.get("parent"), _sort_order(ref.get("idx"))))
        for name in names:
            info = self.chapters[name]
            refs = references.get(name, [])
            readable = (
                len(refs) == 1 and info["course"] is not None
                and refs[0][0] == info["course"] and not info["scorm"]
                and self.courses.get(info["course"]) is True
            )
            self.chapter_order[name] = refs[0][1] if readable else None

    def _load_courses(self, names) -> None:
        missing = sorted({name for name in names if name not in self.courses})
        self.courses.update({name: False for name in missing})
        self.courses.update(_course_states(missing))

    def _load_lessons(self, rows: list) -> None:
        names = [row["name"] for row in rows if row["name"] not in self.lesson_refs]
        for name in names:
            self.lesson_refs[name] = []
        for ref in _get_all_in(
            "Lesson Reference", "lesson", names,
            fields=["parent", "lesson", "idx"],
            extra={"parenttype": "Course Chapter", "parentfield": "lessons"},
        ):
            lesson = ref.get("lesson")
            if lesson in self.lesson_refs:
                self.lesson_refs[lesson].append((ref.get("parent"), _sort_order(ref.get("idx"))))
        chapters = sorted({parent for refs in self.lesson_refs.values() for parent, _idx in refs if isinstance(parent, str) and parent})
        missing = [name for name in chapters if name not in self.chapters]
        if missing:
            chapter_rows = _get_all_in(
                "Course Chapter", "name", missing, fields=["name", "course", "is_scorm_package"]
            )
            found = {row.get("name") for row in chapter_rows}
            self._load_chapters([row for row in chapter_rows if isinstance(row.get("name"), str)])
            for name in missing:
                if name not in found:
                    self.chapters[name] = None
                    self.chapter_order[name] = None



def _course_states(names: list[str]) -> dict[str, bool]:
    states: dict[str, bool] = {}
    for row in _get_all_in("LMS Course", "name", names, fields=["name", "published", "upcoming"]):
        if isinstance(row.get("name"), str):
            states[row["name"]] = _is_live(row)
    return states


def _is_live(row) -> bool:
    # ``upcoming`` courses are in the LMS catalogue but no student can open
    # them, so they are not live (decision, M13 B1).
    return _flag(row.get("published")) and not _flag(row.get("upcoming")) and lms_policy.visible("LMS Course", row["name"])


def _education_links(courses: list[str]) -> dict[str, tuple[str | None, list[str]]]:
    """Map live LMS courses to their Education ``Course`` and ``Program`` names.

    Both links are optional site customisations: a site without Education, or
    whose ``Course`` has neither link field, answers ``(None, [])``.  An LMS
    course linked from two Education courses has no single
    ``education_course`` (``None``); its programs are the union of both.
    """

    if pilot_scope.enabled():
        return {}
    if not courses or not _doctype_installed("Course"):
        return {}
    field = _present_field("Course", _EDUCATION_LINK_FIELDS)
    if field is None:
        return {}
    linked: dict[str, list[str]] = {}
    for row in _get_all_in("Course", field, courses, fields=["name", field]):
        target, education = row.get(field), row.get("name")
        if isinstance(target, str) and isinstance(education, str) and education:
            linked.setdefault(target, []).append(_name(education))
    programs_by_course: dict[str, set[str]] = {}
    education_names = sorted({name for names in linked.values() for name in names})
    if education_names and _doctype_installed("Program Course"):
        for row in _get_all_in(
            "Program Course", "course", education_names,
            fields=["parent", "course"], extra={"parenttype": "Program"},
        ):
            if isinstance(row.get("parent"), str) and row.get("parent"):
                programs_by_course.setdefault(row.get("course"), set()).add(_name(row["parent"]))
    result: dict[str, tuple[str | None, list[str]]] = {}
    for course, educations in linked.items():
        unique = sorted(set(educations))
        programs = sorted(set().union(*(programs_by_course.get(name, set()) for name in unique)))
        if len(programs) > MAX_LMS_PROGRAMS:
            raise frappe.ValidationError("Raven LMS course program count exceeds its bound")
        result[course] = (unique[0] if len(unique) == 1 else None, programs)
    return result


def _node(doctype, kind, row, *, parent, sort_order, published=None, education_course=None, programs=()) -> dict:
    node = {
        "doctype": doctype,
        "name": _name(row.get("name")),
        "kind": kind,
        "parent": parent,
        "title": _title(row.get("title"), fallback=row.get("name")),
        "title_ar": None,
        "sort_order": sort_order,
        "published": published,
        "modified": _rfc3339(_utc(row.get("modified"))),
        "education_course": education_course,
        "programs": list(programs),
    }
    digested = node
    if published is False:
        # A course no student can open is listed only so the API withdraws it.
        # Its title stays at the university (``name`` is the contract's
        # fallback), and its digest covers only what the API acts on, so
        # editing a draft is no change on our side.
        node["title"] = node["name"]
        digested = {key: node[key] for key in ("doctype", "name", "kind", "published")}
    # Every field, ``sort_order`` (the reference row's idx) included: a
    # reorder changes no ``modified`` anywhere, only the child row's idx.
    canonical = json.dumps(digested, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    node["digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return node


def _catalog_page(items: list[dict], next_cursor: str | None) -> dict:
    return {"contract_version": LMS_READ_CONTRACT_VERSION, "items": items, "next_cursor": next_cursor}


def _scan(doctype: str, after: str | None) -> list:
    rows = frappe.get_all(
        doctype,
        filters=([["name", ">", after]] if after is not None else []) + [[key, "=", value] for key, value in pilot_scope.course_filters(doctype).items()],
        fields=list(_SCAN_FIELDS[doctype]),
        order_by="name asc",
        limit=MAX_CATALOG_PAGE_ITEMS,
    )
    if not isinstance(rows, list):
        raise frappe.ValidationError("Raven LMS catalog source is unavailable")
    return [_row(row) for row in rows if pilot_scope.course_allowed(row.get("name") if doctype == "LMS Course" else row.get("course"))]


def _page_size(limit) -> int:
    if limit is None:
        return MAX_CATALOG_PAGE_ITEMS
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_CATALOG_PAGE_ITEMS:
        raise frappe.ValidationError("Raven LMS catalog limit is invalid")
    return limit


def _encode_cursor(rank: int, name: str) -> str:
    """``<rank>~<base64url(name)>``: opaque, stable and inside the contract's alphabet."""

    encoded = urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")
    cursor = f"{rank}~{encoded}"
    if len(cursor) > MAX_CURSOR_LENGTH:
        # Only a name of 140 four-byte characters gets here.  Refusing is
        # loud; a truncated cursor would silently skip or repeat rows.
        raise frappe.ValidationError("Raven LMS catalog cursor is unavailable")
    return cursor


def _parse_cursor(cursor) -> tuple[int, str | None]:
    if cursor is None:
        return 0, None
    if not isinstance(cursor, str) or re.fullmatch(_CURSOR_PATTERN, cursor) is None:
        raise frappe.ValidationError("Raven LMS catalog cursor is invalid")
    rank, separator, encoded = cursor.partition("~")
    if not separator or rank not in {"0", "1", "2"} or not encoded:
        raise frappe.ValidationError("Raven LMS catalog cursor is invalid")
    try:
        name = urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise frappe.ValidationError("Raven LMS catalog cursor is invalid") from None
    if not _is_name(name) or _encode_cursor(int(rank), name) != cursor:
        raise frappe.ValidationError("Raven LMS catalog cursor is invalid")
    return int(rank), name


# --- lesson body ----------------------------------------------------------


def _readable_lesson(lesson: str) -> tuple[dict, str, str]:
    if pilot_scope.enabled():
        metadata = frappe.get_all("Course Lesson", filters={"name": lesson, **pilot_scope.course_filters("Course Lesson")}, fields=["name", "course"], limit=2)
        if len(metadata) != 1 or metadata[0].get("name") != lesson or not pilot_scope.course_allowed(metadata[0].get("course")):
            _deny()
    rows = frappe.get_all(
        "Course Lesson", filters={"name": lesson, **pilot_scope.course_filters("Course Lesson")}, fields=list(_LESSON_CONTENT_FIELDS), limit=2
    )
    # The SQL match follows the site collation; the answer must be the exact
    # string asked about, so ``"x "`` never reads ``"x"``.
    if not isinstance(rows, list) or len(rows) != 1 or _row(rows[0]).get("name") != lesson:
        _deny()
    row = _row(rows[0])
    if not pilot_scope.course_allowed(row.get("course")):
        _deny()
    tree = _Tree()
    tree.prepare("lesson", [row])
    placed = tree.lesson_place(row)
    if placed is None:
        _deny()
    chapter, _order, course = placed
    return row, chapter, course


def _lesson_body(row) -> tuple[str, str]:
    """Return ``(body_format, body)`` the way the LMS renders the lesson.

    The LMS editor writes EditorJS JSON to ``content``; ``body`` (Markdown) is
    the legacy field it falls back to.  ``content`` with at least one block is
    what the student sees, even when no block carries text (a lesson made of
    uploads, images or quizzes): its text is then empty and ``body`` is not
    read.  Only empty or unparseable ``content`` (no blocks, like the LMS's
    own ``get_editorjs_blocks``) falls back to ``body``.
    """

    blocks = _editorjs_blocks(row.get("content"))
    if blocks:
        return "editorjs_text", _editorjs_text(blocks)
    body = row.get("body")
    if not isinstance(body, str) or not body.strip():
        return "markdown", ""
    return ("html" if _HTML_BODY.match(body) else "markdown"), body


def _editorjs_blocks(raw) -> list[dict]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    blocks = data.get("blocks") if isinstance(data, dict) else None
    return [block for block in blocks if isinstance(block, dict) and ("data" not in block or isinstance(block["data"], dict))] if isinstance(blocks, list) else []


def _editorjs_text(blocks: list[dict]) -> str:
    parts: list[str] = []
    for block in blocks:
        kind = block.get("type")
        data = block.get("data") if isinstance(block.get("data"), dict) else {}
        if kind in {"paragraph", "header"}:
            parts.append(_inline_text(data.get("text")))
        elif kind == "list":
            parts.append("\n".join(_list_lines(data.get("items"), depth=0)))
        elif kind == "table":
            rows = data.get("content") if isinstance(data.get("content"), list) else []
            parts.append("\n".join(
                " | ".join(_inline_text(cell) for cell in row) for row in rows if isinstance(row, list)
            ))
        elif kind == "markdown":
            parts.append(data.get("text") if isinstance(data.get("text"), str) else "")
        elif kind == "codeBox":
            parts.append(data.get("code") if isinstance(data.get("code"), str) else "")
        # image, embed, upload, quiz, assignment, program: no student text.
    return "\n\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())


def _list_lines(items, *, depth: int) -> list[str]:
    lines: list[str] = []
    if not isinstance(items, list) or depth > 16:
        return lines
    for item in items:
        if isinstance(item, dict):
            content, children = item.get("content"), item.get("items")
        else:
            content, children = item, None
        text = _inline_text(content)
        if text:
            lines.append(f"{'  ' * depth}- {text}")
        lines.extend(_list_lines(children, depth=depth + 1))
    return lines


# Elements whose content is never text a student reads: dropped with their
# content, not just their tags (T17 §9-ط).  None of them is void, so HTML5
# ignores a self-closing slash: ``<script/>x</script>`` is a script holding
# ``x``.  A self-closed one is therefore an opener whenever a closing tag of
# its name follows, and only a tag otherwise (an editor's bare ``<iframe/>``
# embed).  Same-name nesting is counted, so ``<script><script>x</script>y</script>``
# drops ``y`` too; an unclosed element, or an unfinished tag, drops the rest
# of the value; a stray closing tag goes.  Comments go like elements, and
# both passes repeat until nothing changes, so a tag rebuilt by a removal
# (``<scr<script></script>ipt>``) is removed in turn.  Each pass is linear.
_HIDDEN_TAG = re.compile(r"<(/?)(script|style|iframe|noscript|template|object)\b", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)


def _drop_hidden_elements(text: str) -> str:
    last_closer: dict[str, int] = {}
    for match in _HIDDEN_TAG.finditer(text):
        if match.group(1):
            last_closer[match.group(2).lower()] = match.start()
    kept: list[str] = []
    position = 0
    open_name: str | None = None
    depth = 0
    for match in _HIDDEN_TAG.finditer(text):
        if match.start() < position:
            continue
        end = text.find(">", match.end())
        if end == -1:
            if open_name is None:
                kept.append(text[position:match.start()])
            return "".join(kept)
        closing, name = bool(match.group(1)), match.group(2).lower()
        opener = not closing and (text[end - 1] != "/" or last_closer.get(name, -1) > end)
        if open_name is None:
            kept.append(text[position:match.start()])
            if opener:
                open_name, depth = name, 1
        elif name == open_name:
            depth += 1 if opener else -1 if closing else 0
            if depth == 0:
                open_name = None
        position = end + 1
    if open_name is None:
        kept.append(text[position:])
    return "".join(kept)


def _inline_text(value) -> str:
    if not isinstance(value, str):
        return ""
    text, previous = value, None
    while text != previous:
        previous = text
        text = _drop_hidden_elements(_HTML_COMMENT.sub("", text))
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    return unescape(text).strip()


# --- attachments ----------------------------------------------------------


def _lesson_attachments(row, *, only: str | None = None, digests: bool = False, digest_file: str | None = None) -> list[tuple[dict, str]]:
    """The lesson's indexable attachments as ``(LmsAttachment, disk path)``, by ``file``.

    ``only`` (``lms_file``) answers whether that one file is listed without
    statting or opening the others: the answer is the same list filtered,
    because the attachment-count bound is checked on the candidates first and
    the full list is built only when they exceed it.  ``digests``
    (``lms_lesson_content``) hashes the listed files in ``file`` order while
    ``_DIGEST_BUDGET_BYTES`` lasts; a file past the budget has ``digest=None``
    and the API requests a fresh targeted digest before any byte transfer.
    """

    lesson = row["name"]
    direct = frappe.get_all(
        "File",
        filters={
            "attached_to_doctype": "Course Lesson",
            "attached_to_name": lesson,
            "attached_to_field": ["in", list(_STUDENT_ATTACHMENT_FIELDS)],
        },
        fields=list(_FILE_FIELDS),
        order_by="name asc",
        limit=_MAX_DIRECT_FILE_ROWS + 1,
    )
    if not isinstance(direct, list) or len(direct) > _MAX_DIRECT_FILE_ROWS:
        raise frappe.ValidationError("Raven LMS lesson attachments are unavailable")
    candidates: dict[str, dict] = {}
    for file_row in map(_row, direct):
        # Exact match: the SQL filter follows the collation, the lesson must not.
        if (
            file_row.get("attached_to_name") == lesson
            and file_row.get("attached_to_field") in _STUDENT_ATTACHMENT_FIELDS
            and isinstance(file_row.get("name"), str)
        ):
            candidates[file_row["name"]] = file_row
    for file_row in _linked_files(row):
        candidates.setdefault(file_row["name"], file_row)
    if only is not None and len(candidates) <= MAX_LESSON_ATTACHMENTS:
        attachment = _attachment(candidates[only]) if only in candidates else None
        return [attachment] if attachment is not None else []
    attachments: list[tuple[dict, str]] = []
    for name in sorted(candidates):
        attachment = _attachment(candidates[name])
        if attachment is not None:
            attachments.append(attachment)
    if len(attachments) > MAX_LESSON_ATTACHMENTS:
        raise frappe.ValidationError("Raven LMS lesson attachment count exceeds its bound")
    if only is not None:
        return [item for item in attachments if item[0]["file"] == only]
    if digests:
        budget = _DIGEST_BUDGET_BYTES
        ordered = sorted(attachments, key=lambda item: item[0]["file"] != digest_file)
        for public, path in ordered:
            if public["size"] <= budget:
                budget -= public["size"]
                digest = _sha256_file(path, public["size"])
                if digest is not None:
                    public["digest"] = digest
    return attachments


def _sha256_file(path: str, size: int) -> str | None:
    """SHA-256 of the file, or ``None`` when it no longer has the listed size."""

    digest = hashlib.sha256()
    read = 0
    with open(path, "rb") as handle:
        before = os.fstat(handle.fileno())
        if before.st_size != size:
            return None
        while read < size:
            chunk = handle.read(min(1024 * 1024, size - read))
            if not chunk:
                break
            read += len(chunk)
            digest.update(chunk)
        after = os.fstat(handle.fileno())
    return digest.hexdigest() if read == size and _file_stamp(before) == _file_stamp(after) else None


def _file_stamp(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _linked_files(row) -> list[dict]:
    """``File`` rows behind ``upload`` blocks and ``/files`` links in the displayed field.

    Only the field the student sees is read: ``content`` when it has blocks,
    else ``body`` (``_lesson_body``'s rule), so a link left in a hidden legacy
    body lists nothing.  ``file_url`` is not unique (Frappe dedupes identical
    content into one URL), so each URL resolves to its smallest ``File.name``
    among the rows the instructor rule leaves: a row attached to a lesson as a
    Desk sidebar attachment or to an instructor field is the instructor's, and
    linking it in the body does not make it the student's.
    """

    urls: set[str] = set()
    blocks = _editorjs_blocks(row.get("content"))
    if blocks:
        for block in blocks:
            data = block.get("data") if isinstance(block.get("data"), dict) else {}
            if block.get("type") == "upload" and isinstance(data.get("file_url"), str):
                urls.add(data["file_url"])
        # The decoded block strings, not the raw JSON: there a quoted
        # ``href=\"...\"`` would end in a backslash.
        for text in _strings(blocks, depth=0):
            urls.update(_file_urls(text))
    else:
        urls.update(_file_urls(row.get("body")))
    variants: set[str] = set()
    for url in urls:
        for variant in (url, unquote(url), unescape(url)):
            if _is_local_file_url(variant):
                variants.add(variant)
    if not variants:
        return []
    by_url: dict[str, dict] = {}
    for file_row in map(_row, _get_all_in("File", "file_url", sorted(variants), fields=list(_FILE_FIELDS))):
        url, name = file_row.get("file_url"), file_row.get("name")
        if url not in variants or not isinstance(name, str) or _is_instructor_file(file_row):
            continue
        if url not in by_url or name < by_url[url]["name"]:
            by_url[url] = file_row
    return list(by_url.values())


def _is_private_raven_file(file_row: dict) -> bool:
    # A body link cannot republish a chat upload. A separately attached LMS
    # File record is evaluated on its own academic origin, even if Frappe
    # deduplicated its bytes/URL with a chat upload.
    return (file_row.get("attached_to_doctype") == "Raven Message"
            and (file_row.get("is_private") in (1, True)
                 or str(file_row.get("file_url", "")).startswith("/private/files/")))


def _is_instructor_file(file_row: dict) -> bool:
    """The LMS's own fail-closed rule for a ``File`` attached to a lesson.

    ``r.attached_to_field in INSTRUCTOR_FIELDS or not r.attached_to_field``:
    a Desk sidebar attachment (no field) or one on ``instructor_content`` /
    ``instructor_notes`` is never the student's.  Any other field is refused
    too, exactly as the direct path admits only ``content`` and ``body``.
    """

    if _is_private_raven_file(file_row):
        return True
    if file_row.get("attached_to_doctype") != "Course Lesson":
        return False
    field = file_row.get("attached_to_field")
    return not field or field not in _STUDENT_ATTACHMENT_FIELDS


def _strings(value, *, depth: int):
    if depth > 32:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, depth=depth + 1)


def _file_urls(text) -> set[str]:
    """Every local file URL a substring match like the LMS's ``LOCATE`` would find.

    The text is HTML-unescaped first (``&amp;`` in an ``href``).  A quoted
    value (``href="..."``, ``src='...'``, ``{{ PDF("...") }}``) runs to its
    closing quote, so a name with spaces or parentheses is whole; a bare URL
    (Markdown, plain text) stops at whitespace and loses trailing
    punctuation and an unbalanced closing parenthesis.
    """

    if not isinstance(text, str) or not text:
        return set()
    found: set[str] = set()
    for source in {text, unescape(text)}:
        found.update(match.strip() for match in _QUOTED_FILE_URL.findall(source))
        for match in _FILE_URL.findall(source):
            url = match.rstrip(".,;:!?")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1].rstrip(".,;:!?")
            found.add(url)
    return {url for url in found if url}


def _attachment(file_row: dict) -> tuple[dict, str] | None:
    url = file_row.get("file_url")
    if _is_private_raven_file(file_row):
        return None
    if _flag(file_row.get("is_folder")) or not isinstance(url, str) or not _is_local_file_url(url):
        return None
    name = file_row.get("name")
    if not _is_name(name):
        return None
    file_name = _file_name(file_row.get("file_name"), url)
    if file_name is None:
        return None
    # The bytes are the ones ``file_url`` names on disk, and ``file_name`` is
    # an editable label: both must name the same allowed type, so a
    # ``lecture.pdf`` label on ``/private/files/talk.mp4`` lists nothing.
    extension = _extension(unquote(url).rsplit("/", 1)[-1])
    if extension not in LMS_FILE_CONTENT_TYPES or _extension(file_name) != extension:
        return None
    path = _file_path(name)
    if path is None:
        return None
    size = os.path.getsize(path)
    if not 1 <= size <= _file_cap():
        return None
    return {
        "file": name,
        "file_name": file_name,
        "content_type": LMS_FILE_CONTENT_TYPES[extension],
        "size": size,
        "modified": _rfc3339(_utc(file_row.get("modified"))),
        # Filled by ``lms_lesson_content`` within ``_DIGEST_BUDGET_BYTES``.
        "digest": None,
    }, path


def _file_name(value, url: str) -> str | None:
    for candidate in (value, unquote(url).rsplit("/", 1)[-1]):
        if (
            isinstance(candidate, str)
            and len(candidate) <= MAX_LMS_FILE_NAME_LENGTH
            and re.fullmatch(_FILE_NAME_PATTERN, candidate) is not None
        ):
            stem, dot, extension = candidate.rpartition(".")
            if dot and stem and extension.lower() in LMS_FILE_CONTENT_TYPES:
                return candidate
            # A valid name that is an image, a video or anything else is
            # simply not indexable (decision ق-J).
            return None
    return None


def _extension(name: str) -> str:
    stem, dot, extension = name.rpartition(".")
    return extension.lower() if dot and stem else ""


def _is_local_file_url(url: str) -> bool:
    return url.startswith("/files/") or url.startswith("/private/files/")


def _file_path(name: str) -> str | None:
    """The real on-disk path of a local ``File``, inside the site's file roots only."""

    path = frappe.get_doc("File", name).get_full_path()
    if not isinstance(path, str):
        return None
    real = os.path.realpath(path)
    roots = [
        os.path.realpath(frappe.get_site_path("public", "files")),
        os.path.realpath(frappe.get_site_path("private", "files")),
    ]
    if not any(real.startswith(root + os.sep) for root in roots) or not os.path.isfile(real):
        return None
    return real


def _authorized_file_path(name: str) -> str:
    rows = frappe.get_all("File", filters={"name": name}, fields=list(_FILE_FIELDS), limit=2)
    if not isinstance(rows, list) or len(rows) != 1 or _row(rows[0]).get("name") != name:
        _deny()
    file_row = _row(rows[0])
    url = file_row.get("file_url")
    if _is_instructor_file(file_row) or not isinstance(url, str) or not _is_local_file_url(url):
        # Neither attached to a student field nor servable as a link: the
        # lesson-content rule would never list it, so no lesson is read.
        _deny()
    tried: set[str] = set()
    # The lesson the file is attached to answers almost every request with
    # one indexed read; only an unattached (linked) file needs the scan.
    attached = file_row.get("attached_to_name") if file_row.get("attached_to_doctype") == "Course Lesson" else None
    if _is_name(attached):
        tried.add(attached)
        path = _listed_path(attached, name)
        if path is not None:
            return path
    lessons, truncated = _linking_lessons(url)
    for lesson in lessons:
        if lesson in tried:
            continue
        path = _listed_path(lesson, name)
        if path is not None:
            return path
    if truncated:
        # More lessons link the file than one request reads, and none of the
        # ones read lists it.  Refused loudly: a silent denial would hide a
        # file a published lesson may well show.
        raise frappe.ValidationError("Raven LMS linked lesson count exceeds its bound")
    _deny()


def _listed_path(lesson: str, name: str) -> str | None:
    try:
        row, _chapter, _course = _readable_lesson(lesson)
    except frappe.PermissionError:
        return None
    listed = _lesson_attachments(row, only=name)
    return listed[0][1] if listed else None


def _linking_lessons(url: str) -> tuple[list[str], bool]:
    """Lessons whose student fields contain ``url`` (``LIKE``, as the LMS's ``LOCATE``).

    At most ``_MAX_LINKED_LESSONS`` names, and whether more exist.  The
    patterns are the spellings ``_file_urls`` resolves back to ``url``: as
    stored, percent-encoded, and HTML-escaped (``&amp;`` in an ``href``), so
    every file ``lms_lesson_content`` lists through a link is found here.
    """

    patterns = sorted({_like(variant) for variant in (url, _quoted(url), escape(url, quote=False))})
    or_filters = [[field, "like", pattern] for field in _STUDENT_ATTACHMENT_FIELDS for pattern in patterns]
    found = frappe.get_all(
        "Course Lesson", filters=pilot_scope.course_filters("Course Lesson"), or_filters=or_filters, pluck="name", order_by="name asc", limit=_MAX_LINKED_LESSONS + 1
    )
    if not isinstance(found, list):
        raise frappe.ValidationError("Raven LMS source is unavailable")
    names = [value for value in found if _is_name(value)]
    return names[:_MAX_LINKED_LESSONS], len(found) > _MAX_LINKED_LESSONS


def _quoted(url: str) -> str:
    return quote(url, safe="/")


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _range(offset, length) -> tuple[int, int]:
    if (
        isinstance(offset, bool) or not isinstance(offset, int)
        or isinstance(length, bool) or not isinstance(length, int)
        or not 0 <= offset < MAX_LMS_FILE_BYTES
        or not 1 <= length <= MAX_LMS_FILE_CHUNK_BYTES
        or offset + length > MAX_LMS_FILE_BYTES
    ):
        raise frappe.ValidationError("Raven LMS file range is invalid")
    return offset, length


def _file_cap() -> int:
    """``min(MAX_LMS_FILE_BYTES, the site's max_file_size)``, as Frappe resolves the latter."""

    site = 0
    try:
        megabytes = frappe.db.get_single_value("System Settings", "max_file_size")
        if isinstance(megabytes, int) and not isinstance(megabytes, bool) and megabytes > 0:
            site = megabytes * 1024 * 1024
    except Exception:  # noqa: BLE001 -- an unreadable setting falls back like Frappe does
        site = 0
    if not site:
        configured = frappe.conf.get("max_file_size")
        if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
            site = configured
    return min(MAX_LMS_FILE_BYTES, site or _FRAPPE_DEFAULT_MAX_FILE_BYTES)


# --- small helpers --------------------------------------------------------


def _get_all_in(doctype: str, field: str, values, *, fields: list[str], extra: dict | None = None) -> list:
    values = sorted({value for value in values if isinstance(value, str) and value})
    rows: list = []
    for start in range(0, len(values), MAX_CATALOG_PAGE_ITEMS):
        chunk = values[start:start + MAX_CATALOG_PAGE_ITEMS]
        found = frappe.get_all(doctype, filters={**(extra or {}), field: ["in", chunk]}, fields=fields)
        if not isinstance(found, list):
            raise frappe.ValidationError("Raven LMS source is unavailable")
        rows.extend(_row(row) for row in found)
    return rows


def _doctype_installed(doctype: str) -> bool:
    return bool(frappe.db.exists("DocType", doctype))


def _present_field(doctype: str, candidates) -> str | None:
    try:
        meta = frappe.get_meta(doctype)
    except Exception:  # noqa: BLE001 -- a missing DocType is an absent link
        return None
    return next((field for field in candidates if meta.has_field(field)), None)


def _row(row) -> dict:
    if isinstance(row, dict):
        return row
    raise frappe.ValidationError("Raven LMS source is unavailable")


def _flag(value) -> bool:
    return value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1)


def _is_name(value) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_LMS_NAME_LENGTH
        and re.fullmatch(_TEXT_PATTERN, value) is not None
    )


def _name(value) -> str:
    if not _is_name(value):
        # The value never reaches the message.
        raise frappe.ValidationError("Raven LMS name is invalid")
    return value


def _request_name(value) -> str:
    if not _is_name(value):
        raise frappe.ValidationError("Raven LMS request is invalid")
    return value


def _title(value, *, fallback) -> str:
    text = value if isinstance(value, str) else ""
    text = re.sub(f"[{_CONTROL}]", "", text).strip()[:MAX_LMS_TITLE_LENGTH].strip()
    if not text or re.fullmatch(_TEXT_PATTERN, text) is None:
        return _name(fallback)
    return text


def _sort_order(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_LMS_SORT_ORDER:
        raise frappe.ValidationError("Raven LMS order is invalid")
    return value


def _utc(value) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise frappe.ValidationError("Raven LMS timestamp is invalid") from None
    if not isinstance(value, datetime):
        raise frappe.ValidationError("Raven LMS timestamp is unavailable")
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(UTC)
    # Frappe stores naive system-zone times; the bridge's configured zone is
    # the one ``native_reader`` uses for the same conversion.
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
