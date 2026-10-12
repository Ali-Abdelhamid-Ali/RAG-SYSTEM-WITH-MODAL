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
  ``published=False``, so the API withdraws whatever it had indexed.
* A chapter is listed only through its course's ``Chapter Reference`` row and
  a lesson only through its chapter's ``Lesson Reference`` row; the row's
  ``idx`` is ``sort_order`` and is inside the digest, because the LMS reorders
  with ``frappe.db.set_value`` on the child row and fires no doc event.  A
  lesson the LMS deleted the reference of first is not listed.  SCORM chapters
  and lessons carry no text and are not listed.
* Attachments are the union the LMS itself resolves for a student: ``File``
  rows attached to the lesson's student fields (``content``, ``body``),
  EditorJS ``upload`` blocks, and ``/files/...``/``/private/files/...`` links
  in ``content`` or ``body``.  A Desk sidebar attachment (no
  ``attached_to_field``) and anything attached to ``instructor_content`` or
  ``instructor_notes`` are the instructor's and are never listed; neither
  instructor field is ever read.  Only pdf, pptx, docx and txt are listed
  (decision ق-J: images and video are deferred); remote files, folders and
  files over ``min(MAX_LMS_FILE_BYTES, the site's max_file_size)`` are not.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime
from html import unescape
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
    "name", "file_name", "file_url", "is_folder", "modified",
    "attached_to_doctype", "attached_to_name", "attached_to_field",
]
# Education links an LMS course from its own ``Course`` through a Custom Field
# whose name differs between sites; neither exists in Education's code.
_EDUCATION_LINK_FIELDS = ("lms_course", "custom_lms_course")
_MAX_DIRECT_FILE_ROWS = 1_000
_MAX_LINKED_LESSONS = 50
_FILE_URL = re.compile(r"(?<![\w.~%-])(/(?:private/)?files/[^\s\"'<>()\[\]{}\\|^`]+)")
_HTML_BODY = re.compile(r"^\s*<(?:p|div|h[1-6]|ul|ol|table|section|article|span|br|figure|blockquote)\b", re.IGNORECASE)


# --- the three whitelisted methods ----------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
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
def lms_lesson_content(*, owner_user_id: str, lesson: str) -> dict:
    """Return one lesson's student body and indexable attachments (``LmsLessonContent``)."""

    _require_lms_principal(owner_user_id)
    row, chapter, course = _readable_lesson(_request_name(lesson))
    body_format, body = _lesson_body(row)
    encoded = body.encode("utf-8")
    if len(encoded) > MAX_LESSON_BODY_BYTES:
        raise frappe.ValidationError("Raven LMS lesson body exceeds its bound")
    attachments = [public for public, _path in _lesson_attachments(row)]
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
def lms_file(*, owner_user_id: str, file: str, offset: int, length: int) -> None:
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
    path = _authorized_file_path(name)
    with open(path, "rb") as handle:
        total = os.fstat(handle.fileno()).st_size
        if not 1 <= total <= _file_cap() or start >= total:
            raise frappe.ValidationError("Raven LMS file range is invalid")
        handle.seek(start)
        data = handle.read(min(size, total - start))
    response = frappe.local.response
    response["type"] = "download"
    # A fixed name: the File's own name never reaches a response header.
    response["filename"] = "lms-file.bin"
    response["content_type"] = "application/octet-stream"
    response["filecontent"] = data


# --- the identity extension (T5) ------------------------------------------


def enrolled_live_lms_courses(owner: str, *, limit: int) -> list[str]:
    """The live ``LMS Course`` names ``owner`` holds an ``LMS Enrollment`` in.

    An empty list when the LMS is not installed on the site.  More enrolments
    than ``limit`` is refused, like every other identity list: truncating
    would drop a course the caller's policy depends on.
    """

    if not _doctype_installed("LMS Enrollment"):
        return []
    rows = frappe.get_all(
        "LMS Enrollment",
        filters={"member": owner},
        pluck="course",
        order_by="course asc",
        limit=limit + 1,
    )
    if not isinstance(rows, list):
        raise frappe.ValidationError("Raven library identity lms course source is unavailable")
    if len(rows) > limit:
        raise frappe.ValidationError("Raven library identity lms course count exceeds its bound")
    names = sorted({_name(value) for value in rows if value})
    live = _course_states(names)
    return [name for name in names if live.get(name) is True]


# --- authorization --------------------------------------------------------


def _require_lms_principal(owner_user_id) -> str:
    configured = frappe.conf.get(LMS_SYNC_PRINCIPAL_CONF)
    if (
        not _is_principal(configured)
        or not isinstance(owner_user_id, str)
        or not hmac.compare_digest(owner_user_id.encode("utf-8"), configured.encode("utf-8"))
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
            if order is None:
                return None
            return _node("Course Chapter", "chapter", row, parent=_name(row.get("course")), sort_order=order)
        placed = self.lesson_place(row)
        if placed is None:
            return None
        chapter, order, _course = placed
        return _node("Course Lesson", "lesson", row, parent=chapter, sort_order=order)

    def lesson_place(self, row) -> tuple[str, int, str] | None:
        """Return ``(chapter, idx, course)`` for a readable lesson, else ``None``."""

        if _flag(row.get("is_scorm_package")):
            return None
        chapter = row.get("chapter")
        if not isinstance(chapter, str) or self.chapter_order.get(chapter) is None:
            return None
        info = self.chapters[chapter]
        if row.get("course") != info["course"]:
            return None
        orders = [idx for parent, idx in self.lesson_refs.get(row["name"], []) if parent == chapter]
        if not orders:
            return None
        return chapter, min(orders), info["course"]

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
            orders = [
                idx for parent, idx in references.get(name, [])
                if info["course"] is not None and parent == info["course"]
            ]
            readable = bool(orders) and not info["scorm"] and self.courses.get(info["course"]) is True
            self.chapter_order[name] = min(orders) if readable else None

    def _load_courses(self, names) -> None:
        missing = sorted({name for name in names if name not in self.courses})
        self.courses.update({name: False for name in missing})
        self.courses.update(_course_states(missing))

    def _load_lessons(self, rows: list) -> None:
        chapters = sorted({row.get("chapter") for row in rows if isinstance(row.get("chapter"), str) and row.get("chapter")})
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


def _course_states(names: list[str]) -> dict[str, bool]:
    states: dict[str, bool] = {}
    for row in _get_all_in("LMS Course", "name", names, fields=["name", "published", "upcoming"]):
        if isinstance(row.get("name"), str):
            states[row["name"]] = _is_live(row)
    return states


def _is_live(row) -> bool:
    # ``upcoming`` courses are in the LMS catalogue but no student can open
    # them, so they are not live (decision, M13 B1).
    return _flag(row.get("published")) and not _flag(row.get("upcoming"))


def _education_links(courses: list[str]) -> dict[str, tuple[str | None, list[str]]]:
    """Map live LMS courses to their Education ``Course`` and ``Program`` names.

    Both links are optional site customisations: a site without Education, or
    whose ``Course`` has neither link field, answers ``(None, [])``.  An LMS
    course linked from two Education courses has no single
    ``education_course`` (``None``); its programs are the union of both.
    """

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
    # Every field, ``sort_order`` (the reference row's idx) included: a
    # reorder changes no ``modified`` anywhere, only the child row's idx.
    canonical = json.dumps(node, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    node["digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return node


def _catalog_page(items: list[dict], next_cursor: str | None) -> dict:
    return {"contract_version": LMS_READ_CONTRACT_VERSION, "items": items, "next_cursor": next_cursor}


def _scan(doctype: str, after: str | None) -> list:
    rows = frappe.get_all(
        doctype,
        filters=[["name", ">", after]] if after is not None else [],
        fields=list(_SCAN_FIELDS[doctype]),
        order_by="name asc",
        limit=MAX_CATALOG_PAGE_ITEMS,
    )
    if not isinstance(rows, list):
        raise frappe.ValidationError("Raven LMS catalog source is unavailable")
    return [_row(row) for row in rows]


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
    rows = frappe.get_all(
        "Course Lesson", filters={"name": lesson}, fields=list(_LESSON_CONTENT_FIELDS), limit=2
    )
    # The SQL match follows the site collation; the answer must be the exact
    # string asked about, so ``"x "`` never reads ``"x"``.
    if not isinstance(rows, list) or len(rows) != 1 or _row(rows[0]).get("name") != lesson:
        _deny()
    row = _row(rows[0])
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
    the legacy field it falls back to.  Unparseable ``content`` is no blocks,
    like the LMS's own ``get_editorjs_blocks``.
    """

    text = _editorjs_text(_editorjs_blocks(row.get("content")))
    if text:
        return "editorjs_text", text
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
    return [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []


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


def _inline_text(value) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    return unescape(text).strip()


# --- attachments ----------------------------------------------------------


def _lesson_attachments(row) -> list[tuple[dict, str]]:
    """The lesson's indexable attachments as ``(LmsAttachment, disk path)``, by ``file``."""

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
    attachments: list[tuple[dict, str]] = []
    for name in sorted(candidates):
        attachment = _attachment(candidates[name])
        if attachment is not None:
            attachments.append(attachment)
    if len(attachments) > MAX_LESSON_ATTACHMENTS:
        raise frappe.ValidationError("Raven LMS lesson attachment count exceeds its bound")
    return attachments


def _linked_files(row) -> list[dict]:
    """``File`` rows behind ``upload`` blocks and ``/files`` links in ``content`` or ``body``.

    ``file_url`` is not unique (Frappe dedupes identical content into one
    URL), so each URL resolves to its smallest ``File.name``.
    """

    urls: set[str] = set()
    for block in _editorjs_blocks(row.get("content")):
        data = block.get("data") if isinstance(block.get("data"), dict) else {}
        if block.get("type") == "upload" and isinstance(data.get("file_url"), str):
            urls.add(data["file_url"])
    for field in _STUDENT_ATTACHMENT_FIELDS:
        value = row.get(field)
        if isinstance(value, str):
            urls.update(match.rstrip(".,;:!?") for match in _FILE_URL.findall(value))
    variants: dict[str, str] = {}
    for url in urls:
        if not _is_local_file_url(url):
            continue
        for variant in (url, unquote(url)):
            variants.setdefault(variant, url)
    if not variants:
        return []
    by_url: dict[str, dict] = {}
    for file_row in map(_row, _get_all_in("File", "file_url", sorted(variants), fields=list(_FILE_FIELDS))):
        url, name = file_row.get("file_url"), file_row.get("name")
        if url in variants and isinstance(name, str) and (url not in by_url or name < by_url[url]["name"]):
            by_url[url] = file_row
    return list(by_url.values())


def _attachment(file_row: dict) -> tuple[dict, str] | None:
    url = file_row.get("file_url")
    if _flag(file_row.get("is_folder")) or not isinstance(url, str) or not _is_local_file_url(url):
        return None
    name = file_row.get("name")
    if not _is_name(name):
        return None
    file_name = _file_name(file_row.get("file_name"), url)
    if file_name is None:
        return None
    path = _file_path(name)
    if path is None:
        return None
    size = os.path.getsize(path)
    if not 1 <= size <= _file_cap():
        return None
    extension = file_name.rpartition(".")[2].lower()
    return {
        "file": name,
        "file_name": file_name,
        "content_type": LMS_FILE_CONTENT_TYPES[extension],
        "size": size,
        "modified": _rfc3339(_utc(file_row.get("modified"))),
        # Hashing up to 64 files of 50 MiB per lesson read would cost the
        # bench more than the API's own check of the bytes it receives.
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
    for lesson in _candidate_lessons(file_row):
        try:
            row, _chapter, _course = _readable_lesson(lesson)
        except frappe.PermissionError:
            continue
        for public, path in _lesson_attachments(row):
            if public["file"] == name:
                return path
    _deny()


def _candidate_lessons(file_row: dict) -> list[str]:
    lessons: set[str] = set()
    if (
        file_row.get("attached_to_doctype") == "Course Lesson"
        and file_row.get("attached_to_field") in _STUDENT_ATTACHMENT_FIELDS
        and _is_name(file_row.get("attached_to_name"))
    ):
        lessons.add(file_row["attached_to_name"])
    url = file_row.get("file_url")
    if isinstance(url, str) and _is_local_file_url(url):
        patterns = sorted({_like(url), _like(_quoted(url))})
        or_filters = [[field, "like", pattern] for field in _STUDENT_ATTACHMENT_FIELDS for pattern in patterns]
        found = frappe.get_all(
            "Course Lesson", or_filters=or_filters, pluck="name", order_by="name asc", limit=_MAX_LINKED_LESSONS
        )
        if isinstance(found, list):
            lessons.update(value for value in found if _is_name(value))
    return sorted(lessons)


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
