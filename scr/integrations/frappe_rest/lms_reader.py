"""The LMS content reader over the standard Frappe REST API (review-fix-a, 2026-11-01).

``FrappeRestLmsReader`` satisfies the library's ``LmsContentReader[LmsCatalogPage,
LmsLessonContent]`` port (``scr/stores/library/lms_ports.py``) exactly as the
legacy bridge client ``scr/integrations/lms_reader.py::FrappeLmsReader`` does:
the same three methods, the same contract models, and the same two error
types (``LmsReaderUnavailable`` for a transient outage, ``LmsReaderRejected``
for everything else), so ``LmsSyncService`` runs unchanged.  The composition
root picks one of the two by ``RAVEN_INTEGRATION_MODE``
(``RavenIntegration.lms_content_reader``).

It reads with the read-only **service** account (``FRAPPE_REST_SERVICE_KEY_FILE``)
and writes nothing.  No code runs inside the university's bench.

What a student can see is what is listed (the bridge's rules, ``lms_text``)
---------------------------------------------------------------------------
* A course is live when ``published`` is set and ``upcoming`` is not; any
  other course is listed alone with ``published=False`` so the sync withdraws it.
* A chapter is listed only through its live course's ``chapters`` child rows
  (``Chapter Reference``), a lesson only through its readable chapter's
  ``lessons`` rows (``Lesson Reference``); the row's ``idx`` is ``sort_order``.
  SCORM chapters and lessons carry no text and are not listed.
* ``education_course`` is ``None`` and ``programs`` is empty: REST mode grants
  only through ``LMS Enrollment`` (``RestLibraryIdentityClient``).
* ``lesson_content`` answers only a lesson the last ``catalog_pages`` placed
  (the sync always reads the catalogue first), never an instructor field.
  Attachments are the lesson's ``File`` rows on ``content``/``body`` plus the
  files its displayed field links, filtered by ``lms_text``.  ``digest`` is
  ``None`` (REST cannot hash without downloading); the sync then keys the
  attachment by its listing, as it already does for the bridge.
* ``file_bytes`` downloads only a file the last ``lesson_content`` listed,
  checks its exact size and, when given, its SHA-256.

Never a partial catalogue: a doctype scan that passes
``FRAPPE_REST_LMS_MAX_ROWS`` raises ``too_many_pages``.  No error text quotes
Frappe, a lesson body or a file byte.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeRateLimited,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.lms_text import (
    STUDENT_ATTACHMENT_FIELDS,
    attachment_fields,
    is_lms_name,
    is_student_file,
    lesson_body,
    linked_file_urls,
    lms_title,
    node_digest,
    rfc3339,
    sort_order,
)
from scr.integrations.frappe_rest.parsing import FrappeValueError, frappe_bool, frappe_datetime
from scr.integrations.frappe_rest.settings import LmsRestReaderSettings
from scr.integrations.lms_contract import (
    LMS_READ_CONTRACT_VERSION,
    MAX_CATALOG_PAGE_ITEMS,
    MAX_LESSON_ATTACHMENTS,
    MAX_LESSON_BODY_BYTES,
    LmsCatalogPage,
    LmsLessonContent,
    LmsNode,
)
from scr.integrations.lms_reader import LmsReaderRejected, LmsReaderUnavailable

__all__ = ["LMS_FILE_FIELDS", "FrappeRestLmsReader"]

_COURSE_FIELDS = ("name", "title", "published", "upcoming", "modified")
_CHAPTER_FIELDS = ("name", "title", "course", "is_scorm_package", "modified")
_LESSON_FIELDS = ("name", "title", "chapter", "course", "is_scorm_package", "modified")
_LESSON_CONTENT_FIELDS = ("name", "chapter", "course", "is_scorm_package", "modified", "content", "body")
#: The ``File`` fields the reader lists (never ``content_hash``: it is MD5).
LMS_FILE_FIELDS: tuple[str, ...] = (
    "name", "file_name", "file_url", "file_size", "is_folder", "is_private", "modified",
    "attached_to_doctype", "attached_to_name", "attached_to_field",
)
#: A lesson's direct ``File`` rows read at once; more is a broken lesson.
_MAX_DIRECT_FILE_ROWS = 500
#: ``file_url IN (...)`` values per request.
_URL_BATCH = 50

@contextmanager
def _as_reader_errors() -> Iterator[None]:
    """Frappe's typed errors as the reader's two fixed classes; no text is kept."""

    try:
        yield
    except (LmsReaderRejected, LmsReaderUnavailable):
        raise
    except FrappeRateLimited as error:
        raise LmsReaderUnavailable("LMS REST source is busy", code="busy",
                                   retry_after_seconds=error.retry_after_seconds) from None
    except FrappeUnavailable as error:
        raise LmsReaderUnavailable("LMS REST source is unavailable", code="transport",
                                   retry_after_seconds=error.retry_after_seconds) from None
    except (FrappeAuthError, FrappePermissionDenied, FrappeNotFound):
        raise LmsReaderRejected("LMS REST source denied the read", code="denied") from None
    except (FrappeRestError, FrappeValueError, ValidationError, ValueError, TypeError, KeyError):
        raise LmsReaderRejected("LMS REST answer violates the contract", code="invalid_response") from None


class FrappeRestLmsReader:
    """Synchronous LMS reader over REST; callers run it outside the event loop.

    Satisfies ``scr.stores.library.lms_ports.LmsContentReader`` with
    ``LmsCatalogPage`` and ``LmsLessonContent``.
    """

    def __init__(self, client: FrappeRestClient, *, settings: LmsRestReaderSettings, max_file_bytes: int) -> None:
        if isinstance(max_file_bytes, bool) or not isinstance(max_file_bytes, int) or max_file_bytes < 1:
            raise ValueError("LMS REST reader file cap is invalid")
        self._client = client
        self._settings = settings
        self._zone: ZoneInfo = client.settings.zone
        self._max_file_bytes = min(max_file_bytes, settings.max_file_bytes)
        #: lesson -> (chapter, course), from the last catalogue read.
        self._placements: dict[str, tuple[str, str]] = {}
        #: file -> (file_url, size), from the last lesson read.
        self._listed_files: dict[str, tuple[str, int]] = {}

    def close(self) -> None:
        # The client is the integration's shared pool; it closes it.
        return None

    # -- LmsContentReader -------------------------------------------------------

    def catalog_pages(self) -> Iterator[LmsCatalogPage]:
        with _as_reader_errors():
            nodes = self._catalogue_nodes()
        pages = [nodes[index:index + MAX_CATALOG_PAGE_ITEMS] for index in range(0, len(nodes), MAX_CATALOG_PAGE_ITEMS)] or [[]]
        for number, items in enumerate(pages, start=1):
            next_cursor = f"page-{number + 1}" if number < len(pages) else None
            with _as_reader_errors():
                page = LmsCatalogPage(contract_version=LMS_READ_CONTRACT_VERSION, items=tuple(items), next_cursor=next_cursor)
            yield page

    def lesson_content(self, lesson: str, *, digest_file: str | None = None) -> LmsLessonContent:
        # ``digest_file`` is accepted for the legacy signature; REST lists no digest.
        del digest_file
        if not is_lms_name(lesson):
            raise LmsReaderRejected("LMS lesson request is invalid", code="invalid_request")
        placed = self._placements.get(lesson)
        if placed is None:
            raise LmsReaderRejected("LMS lesson is not readable", code="denied")
        chapter, course = placed
        with _as_reader_errors():
            row = self._one("Course Lesson", lesson, _LESSON_CONTENT_FIELDS)
            if frappe_bool(row.get("is_scorm_package") or 0):
                raise LmsReaderRejected("LMS lesson is not readable", code="denied")
            body_format, body = lesson_body(row.get("content"), row.get("body"))
            encoded = body.encode("utf-8")
            if len(encoded) > MAX_LESSON_BODY_BYTES:
                raise LmsReaderRejected("LMS lesson body exceeds its bound", code="invalid_response")
            attachments = self._attachments(lesson, row)
            content = LmsLessonContent.model_validate({
                "contract_version": LMS_READ_CONTRACT_VERSION,
                "lesson": lesson,
                "course": course,
                "chapter": chapter,
                "modified": rfc3339(frappe_datetime(row.get("modified"), self._zone)),
                "body_html": body,
                "body_format": body_format,
                "body_digest": hashlib.sha256(encoded).hexdigest(),
                "attachments": [item for item, _url in attachments],
            })
        self._listed_files = {item["file"]: (url, item["size"]) for item, url in attachments}
        return content

    def file_bytes(self, file: str, size: int, *, digest: str | None = None) -> bytes:
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise LmsReaderRejected("LMS file size is invalid", code="invalid_request")
        if size > self._max_file_bytes:
            raise LmsReaderRejected("LMS file exceeds the size limit", code="file_too_large")
        listed = self._listed_files.get(file)
        if listed is None:
            raise LmsReaderRejected("LMS file is not a listed attachment", code="denied")
        url, listed_size = listed
        if listed_size != size:
            raise LmsReaderRejected("LMS file listing changed", code="file_size_mismatch")
        with _as_reader_errors():
            content = self._client.download_file(url, principal="service", limit=self._max_file_bytes)
        if len(content) != size:
            raise LmsReaderRejected("LMS file has the wrong length", code="file_size_mismatch")
        if digest is not None and not hmac.compare_digest(hashlib.sha256(content).hexdigest(), digest):
            raise LmsReaderRejected("LMS file digest does not match its listing", code="file_digest_mismatch")
        return content

    # -- the catalogue ----------------------------------------------------------

    def _catalogue_nodes(self) -> list[LmsNode]:
        courses = self._scan("LMS Course", _COURSE_FIELDS)
        live = {row["name"] for row in courses if self._is_live(row)}
        chapter_refs = self._references("LMS Course", sorted(live), child="chapters", target="chapter")
        chapters = self._scan("Course Chapter", _CHAPTER_FIELDS)
        chapter_place: dict[str, tuple[str, int]] = {}
        for row in chapters:
            refs = chapter_refs.get(row["name"], [])
            if (
                len(refs) == 1 and refs[0][0] == row.get("course") and refs[0][0] in live
                and not frappe_bool(row.get("is_scorm_package") or 0)
            ):
                chapter_place[row["name"]] = refs[0]
        lesson_refs = self._references("Course Chapter", sorted(chapter_place), child="lessons", target="lesson")
        lessons = self._scan("Course Lesson", _LESSON_FIELDS)
        nodes: list[LmsNode] = []
        for row in courses:
            published = row["name"] in live
            nodes.append(self._node("LMS Course", "course", row, parent=None, order=0, published=published))
        for row in chapters:
            placed = chapter_place.get(row["name"])
            if placed is not None:
                nodes.append(self._node("Course Chapter", "chapter", row, parent=placed[0], order=placed[1]))
        placements: dict[str, tuple[str, str]] = {}
        for row in lessons:
            refs = lesson_refs.get(row["name"], [])
            if len(refs) != 1 or frappe_bool(row.get("is_scorm_package") or 0):
                continue
            chapter, order = refs[0]
            course = chapter_place[chapter][0]
            if row.get("course") not in (None, "", course):
                continue
            placements[row["name"]] = (chapter, course)
            nodes.append(self._node("Course Lesson", "lesson", row, parent=chapter, order=order))
        self._placements = placements
        return nodes

    def _scan(self, doctype: str, fields: Sequence[str]) -> list[dict[str, Any]]:
        """Every row of ``doctype`` in ``name`` order, keyset-paged; never truncated."""

        rows: list[dict[str, Any]] = []
        after: str | None = None
        page_size = self._settings.page_size
        while True:
            filters = [("name", ">", after)] if after is not None else []
            page = self._client.list_documents(
                doctype, principal="service", filters=filters, fields=fields, order_by="name asc", limit=page_size,
            )
            for row in page:
                if not is_lms_name(row.get("name")):
                    raise FrappeValueError("LMS row name is invalid")
            rows.extend(page)
            if len(rows) > self._settings.max_rows_per_doctype:
                raise LmsReaderRejected("LMS catalogue has too many rows", code="too_many_pages")
            if len(page) < page_size:
                return rows
            last = page[-1]["name"]
            if after is not None and last <= after:
                raise LmsReaderRejected("LMS catalogue cursor did not advance", code="cursor_not_advancing")
            after = last

    def _references(
        self, doctype: str, parents: Sequence[str], *, child: str, target: str
    ) -> dict[str, list[tuple[str, int]]]:
        """``target -> [(parent, idx)]`` from each parent's child table."""

        references: dict[str, list[tuple[str, int]]] = {}
        for parent in parents:
            document = self._client.get_document(doctype, parent, principal="service")
            if document.get("name") != parent:
                raise FrappeValueError("LMS document answers another name")
            rows = document.get(child) or []
            if not isinstance(rows, list):
                raise FrappeValueError("LMS child table is invalid")
            for row in rows:
                name = row.get(target) if isinstance(row, dict) else None
                order = sort_order(row.get("idx")) if isinstance(row, dict) else None
                if is_lms_name(name) and order is not None:
                    references.setdefault(name, []).append((parent, order))
        return references

    @staticmethod
    def _is_live(row: dict[str, Any]) -> bool:
        return frappe_bool(row.get("published") or 0) and not frappe_bool(row.get("upcoming") or 0)

    def _node(
        self, doctype: str, kind: str, row: dict[str, Any], *, parent: str | None, order: int,
        published: bool | None = None,
    ) -> LmsNode:
        name = row["name"]
        node: dict[str, Any] = {
            "doctype": doctype,
            "name": name,
            "kind": kind,
            "parent": parent,
            "title": name if published is False else lms_title(row.get("title"), fallback=name),
            "title_ar": None,
            "sort_order": order,
            "published": published,
            "modified": rfc3339(frappe_datetime(row.get("modified"), self._zone)),
            "education_course": None,
            "programs": [],
        }
        node["digest"] = node_digest(node)
        return LmsNode.model_validate(node)

    # -- one lesson -------------------------------------------------------------

    def _one(self, doctype: str, name: str, fields: Sequence[str]) -> dict[str, Any]:
        rows = self._client.list_documents(
            doctype, principal="service", filters=(("name", "=", name),), fields=fields, limit=2,
        )
        # The SQL match follows the site collation; the answer must be the exact name.
        if len(rows) != 1 or rows[0].get("name") != name:
            raise LmsReaderRejected("LMS document is not readable", code="denied")
        return rows[0]

    def _attachments(self, lesson: str, row: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        direct = self._client.list_documents(
            "File", principal="service",
            filters=(
                ("attached_to_doctype", "=", "Course Lesson"),
                ("attached_to_name", "=", lesson),
                ("attached_to_field", "in", list(STUDENT_ATTACHMENT_FIELDS)),
            ),
            fields=LMS_FILE_FIELDS, order_by="name asc", limit=_MAX_DIRECT_FILE_ROWS,
        )
        if len(direct) >= _MAX_DIRECT_FILE_ROWS:
            raise LmsReaderRejected("LMS lesson attachments exceed their bound", code="invalid_response")
        candidates: dict[str, dict[str, Any]] = {
            file_row["name"]: file_row for file_row in direct
            if file_row.get("attached_to_name") == lesson and isinstance(file_row.get("name"), str)
        }
        for file_row in self._linked_files(row):
            candidates.setdefault(file_row["name"], file_row)
        listed: list[tuple[dict[str, Any], str]] = []
        for name in sorted(candidates):
            file_row = candidates[name]
            fields = attachment_fields(file_row, max_bytes=self._max_file_bytes)
            if fields is None:
                continue
            file, file_name, content_type, size = fields
            listed.append(({
                "file": file, "file_name": file_name, "content_type": content_type, "size": size,
                "modified": rfc3339(frappe_datetime(file_row.get("modified"), self._zone)), "digest": None,
            }, file_row["file_url"]))
        if len(listed) > MAX_LESSON_ATTACHMENTS:
            raise LmsReaderRejected("LMS lesson attachment count exceeds its bound", code="invalid_response")
        return listed

    def _linked_files(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        """``File`` rows behind the displayed field's links; one row (the smallest name) per URL."""

        urls = sorted(linked_file_urls(row.get("content"), row.get("body")))
        by_url: dict[str, dict[str, Any]] = {}
        for start in range(0, len(urls), _URL_BATCH):
            batch = urls[start:start + _URL_BATCH]
            for file_row in self._client.list_documents(
                "File", principal="service", filters=(("file_url", "in", batch),), fields=LMS_FILE_FIELDS,
                order_by="name asc", limit=len(batch) * 4,
            ):
                url, name = file_row.get("file_url"), file_row.get("name")
                if url not in batch or not isinstance(name, str) or not is_student_file(file_row):
                    continue
                if url not in by_url or name < by_url[url]["name"]:
                    by_url[url] = file_row
        return list(by_url.values())
