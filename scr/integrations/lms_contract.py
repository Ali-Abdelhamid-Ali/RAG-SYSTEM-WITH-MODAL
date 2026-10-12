"""The LMS read contract between the Frappe bridge and the API (``lms-read-v1``).

M13 reads the university's LMS (``LMS Course`` -> ``Course Chapter`` ->
``Course Lesson`` -> body + attached ``File`` rows) **through the bridge**, the
same way ``library_identity`` reads enrolment: Frappe ORM reads inside the
university's own bench, behind a signed request from the API.  Nothing on our
side connects to their database.  This module is the whole wire shape of those
reads, as pure, frozen Pydantic v2 models with ``extra="forbid"``:

* ``LmsCatalogPage`` / ``LmsNode`` -- the bridge's ``lms_catalog`` method (T6),
  one bounded page of published courses, their chapters and lessons.
* ``LmsLessonContent`` / ``LmsAttachment`` -- ``lms_lesson_content`` (T7): one
  lesson body plus the metadata of its indexable attachments.  ``lms_file``
  (T7) returns the bytes of one listed attachment; its byte cap is
  ``MAX_LMS_FILE_BYTES``.
* ``LmsSyncNotice`` -- what a bridge ``doc_events`` hook posts to the API (T13).
* ``LmsIdentityExtension`` -- the one field ``library_identity`` adds (T5).
* ``Lms*Request`` -- the request bodies of the three bridge read methods.

The bridge cannot import ``scr``.  The shared truth is therefore the JSON
Schema generated from these models, committed under ``test/contracts/lms/``
and pinned byte-for-byte by ``test/scr/integrations/test_lms_contract.py``.

Decision: who signs a read that has no student
----------------------------------------------
Every bridge read today is ``native-read`` with an **owner claim** that
``verify_frappe_request`` compares byte-for-byte with ``hmac.compare_digest``
(``raven_chat_bridge/service_auth.py``); ``library_identity`` uses the
owner-only variant (no channel claim, and a channel-bearing signature is
refused).  A catalogue or lesson read has no student, so it is signed with:

* purpose ``native-read`` (the existing read keyring; no new purpose, so the
  shared ``scr/shared/service_auth.py`` core and the offline service-auth
  wheel do not change), owner-only variant (no channel claim);
* owner claim = one **dedicated service principal**, configured on both sides
  and required to be identical: ``RAVEN_LMS_SYNC_PRINCIPAL`` in the API's
  environment and ``raven_chat_bridge_lms_sync_principal`` in the bench's
  ``site_config.json``.  Its form is fixed by ``LMS_SYNC_PRINCIPAL_PATTERN``:
  ``<label>@service.invalid``.  ``.invalid`` is reserved (RFC 2606), so it can
  never be a real mailbox or a student's ERP identity;
* the bridge's LMS methods refuse (as unauthorized, before any read) when the
  site key is unset or malformed, when the claim differs from it, or when a
  ``User`` with that name exists.  The last rule keeps the two identity spaces
  disjoint: a student-scoped signature can never be presented at an LMS
  method, and an LMS signature presented at ``library_identity`` names an
  unknown user, which that method already answers with its no-body denial;
* everything else ``verify_frappe_request`` binds is unchanged: site, the
  key's purpose/site binding, ``@method``/``@authority``/``@target-uri`` (so a
  signature for ``lms_catalog`` cannot be replayed at ``lms_file``),
  ``content-digest`` over the exact body, freshness and single-use nonce.

Rejected alternatives: a new ``lms-read`` purpose with its own keyring (the
strongest separation, but it changes the shared core, the offline wheel and
the bridge keyring layout for no gain over a principal the bridge pins); a
real Frappe ``User`` with a role (needs a write to the university's
``tabUser``/``tabHas Role``, which §1.2 rules out without their approval); and
an empty or absent owner claim (``require_owner=True`` exists precisely so an
absent claim is a failure, not a wildcard).

The reverse direction, ``LmsSyncNotice`` posted by the bridge to
``POST /v1/admin/lms-sync/notify`` (T13), is signed by the bridge with the
existing ``library-admin`` purpose and the **same** principal as an owner-only
claim; T13 adds that route to ``_route_policy`` *before* the ``/v1/admin/``
catch-all, with ``require_owner=True, allow_owner_without_channel=True``.

Frappe wraps a whitelisted method's return value as ``{"message": ...}``; the
models describe the inner value.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "LMS_CONTRACT_MODELS",
    "LMS_FILE_CONTENT_TYPES",
    "LMS_READ_CONTRACT_VERSION",
    "LMS_SYNC_PRINCIPAL_PATTERN",
    "MAX_CATALOG_PAGE_ITEMS",
    "MAX_LESSON_ATTACHMENTS",
    "MAX_LESSON_BODY_BYTES",
    "MAX_LMS_COURSE_IDS",
    "MAX_LMS_FILE_BYTES",
    "MAX_LMS_NAME_LENGTH",
    "MAX_LMS_PROGRAMS",
    "MAX_LMS_TITLE_LENGTH",
    "LmsAttachment",
    "LmsCatalogPage",
    "LmsCatalogRequest",
    "LmsFileRequest",
    "LmsIdentityExtension",
    "LmsLessonContent",
    "LmsLessonContentRequest",
    "LmsNode",
    "LmsSyncNotice",
    "lms_contract_json_schemas",
    "validate_lms_sync_principal",
]

LMS_READ_CONTRACT_VERSION = "lms-read-v1"

# One catalogue page.  The API pages until ``next_cursor`` is null.
MAX_CATALOG_PAGE_ITEMS = 500
# ``Course Lesson.body`` as UTF-8 bytes (not characters).
MAX_LESSON_BODY_BYTES = 512 * 1024
# The default of ``scr.helper.MAX_UPLOAD_BYTES`` (50 MiB), fixed here as a
# literal so the published JSON Schema does not depend on the environment.  A
# reader enforces ``min(MAX_LMS_FILE_BYTES, scr.helper.MAX_UPLOAD_BYTES)``; the
# test pins this value to the helper's declared default.
MAX_LMS_FILE_BYTES = 50 * 1024 * 1024
MAX_LESSON_ATTACHMENTS = 64
# The bridge's identity bound (``native_reader._MAX_IDENTITY_COURSES``).
MAX_LMS_COURSE_IDS = 512
MAX_LMS_PROGRAMS = 256
# Frappe's ``name`` column is VARCHAR(140); ``_MAX_IDENTITY_LENGTH`` matches.
MAX_LMS_NAME_LENGTH = 140
MAX_LMS_TITLE_LENGTH = 512
MAX_LMS_FILE_NAME_LENGTH = 255
MAX_LMS_SORT_ORDER = 1_000_000
MAX_CURSOR_LENGTH = 512

# Indexable attachment types (pdf, pptx, docx, txt).  Video and images are
# deferred; the bridge omits other attachments from ``attachments``.
LMS_FILE_CONTENT_TYPES: dict[str, str] = {
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
}

LMS_SYNC_PRINCIPAL_PATTERN = r"^[a-z0-9][a-z0-9-]{2,62}@service\.invalid$"

# Patterns are written in the subset Python ``re``, Pydantic's Rust ``regex``
# and ECMA-262 (JSON Schema) all read identically: ``\x`` escapes, no
# lookaround.  C0, DEL and C1 controls are refused anywhere; whitespace is
# refused at either end (a trailing space is a second identity to Python and
# the same one to ``utf8mb4_unicode_ci``).
_CONTROL = r"\x00-\x1f\x7f-\x9f"
_TEXT_PATTERN = rf"^[^\s{_CONTROL}](?:[^{_CONTROL}]*[^\s{_CONTROL}])?$"
_FILE_NAME_PATTERN = rf"^[^\s{_CONTROL}/\\](?:[^{_CONTROL}/\\]*[^\s{_CONTROL}/\\])?$"
_SHA256_PATTERN = r"^[0-9a-f]{64}$"
_CURSOR_PATTERN = rf"^[A-Za-z0-9_.~-]{{1,{MAX_CURSOR_LENGTH}}}$"


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


LmsName = Annotated[
    str,
    Field(min_length=1, max_length=MAX_LMS_NAME_LENGTH, pattern=_TEXT_PATTERN),
]
LmsTitle = Annotated[
    str,
    Field(min_length=1, max_length=MAX_LMS_TITLE_LENGTH, pattern=_TEXT_PATTERN),
]
Sha256Hex = Annotated[str, Field(pattern=_SHA256_PATTERN, description="Lowercase SHA-256 hex digest.")]
UtcTimestamp = Annotated[
    AwareDatetime,
    AfterValidator(_utc),
    Field(description="Timezone-aware; normalised to UTC. Frappe stores naive system-zone times, so the bridge converts them."),
]
LmsCursor = Annotated[
    str,
    Field(pattern=_CURSOR_PATTERN, max_length=MAX_CURSOR_LENGTH, description="Opaque; the API echoes it unchanged."),
]
LmsSyncPrincipal = Annotated[
    str,
    Field(
        pattern=LMS_SYNC_PRINCIPAL_PATTERN,
        max_length=MAX_LMS_NAME_LENGTH,
        description="The dedicated LMS sync service principal, signed as the owner claim.",
    ),
]
NodeKind = Literal["course", "chapter", "lesson"]
NodeDoctype = Literal["LMS Course", "Course Chapter", "Course Lesson"]
FileContentType = Literal[
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
]

_DOCTYPE_BY_KIND: dict[str, str] = {
    "course": "LMS Course",
    "chapter": "Course Chapter",
    "lesson": "Course Lesson",
}


def validate_lms_sync_principal(value: object) -> str:
    """Return ``value`` if it is a well-formed LMS sync principal, else raise ``ValueError``.

    Used by both configuration readers (``RAVEN_LMS_SYNC_PRINCIPAL`` on the
    API, ``raven_chat_bridge_lms_sync_principal`` on the bench).  The value is
    never echoed in the error.
    """

    if not isinstance(value, str) or re.fullmatch(LMS_SYNC_PRINCIPAL_PATTERN, value) is None:
        raise ValueError("LMS sync principal is invalid")
    return value


def _unique(values: tuple[str, ...], label: str) -> tuple[str, ...]:
    if len(set(values)) != len(values):
        raise ValueError(f"{label} must not repeat a value")
    return values


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LmsNode(_Contract):
    """One course, chapter or lesson of the LMS tree.

    ``parent`` is null for a course, the ``LMS Course`` name for a chapter and
    the ``Course Chapter`` name for a lesson.  ``published`` is the course's
    ``published`` flag and is null below a course.  ``education_course`` (the
    Education ``Course`` linked through ``lms_course``/``custom_lms_course``)
    and ``programs`` (the ``Program`` names of its ``Program Course`` rows)
    describe a course only.  ``digest`` is the bridge's SHA-256 over the
    node's own fields, so an unchanged digest means nothing to re-import.
    """

    doctype: NodeDoctype
    name: LmsName
    kind: NodeKind
    parent: LmsName | None
    title: LmsTitle
    title_ar: LmsTitle | None
    sort_order: int = Field(strict=True, ge=0, le=MAX_LMS_SORT_ORDER)
    published: bool | None = Field(strict=True)
    modified: UtcTimestamp
    digest: Sha256Hex
    education_course: LmsName | None
    programs: tuple[LmsName, ...] = Field(max_length=MAX_LMS_PROGRAMS)

    @model_validator(mode="after")
    def _shape_matches_kind(self) -> "LmsNode":
        if self.doctype != _DOCTYPE_BY_KIND[self.kind]:
            raise ValueError("LMS node doctype does not match its kind")
        _unique(self.programs, "programs")
        if self.kind == "course":
            if self.parent is not None or self.published is None:
                raise ValueError("an LMS course has no parent and a published flag")
        elif (
            self.parent is None
            or self.published is not None
            or self.education_course is not None
            or self.programs
        ):
            raise ValueError("an LMS chapter or lesson has a parent and no course-only fields")
        return self


class LmsCatalogPage(_Contract):
    """One page of ``lms_catalog``; ``next_cursor`` is opaque and null on the last page."""

    contract_version: Literal["lms-read-v1"]
    items: tuple[LmsNode, ...] = Field(max_length=MAX_CATALOG_PAGE_ITEMS)
    next_cursor: LmsCursor | None

    @model_validator(mode="after")
    def _items_are_unique(self) -> "LmsCatalogPage":
        keys = [(item.doctype, item.name) for item in self.items]
        if len(set(keys)) != len(keys):
            raise ValueError("an LMS catalogue page must not repeat a node")
        return self


class LmsAttachment(_Contract):
    """Metadata of one indexable ``File`` attached to a lesson (no bytes, no URL)."""

    file: LmsName = Field(description="The File document name; the only handle lms_file accepts.")
    file_name: str = Field(min_length=1, max_length=MAX_LMS_FILE_NAME_LENGTH, pattern=_FILE_NAME_PATTERN)
    content_type: FileContentType
    size: int = Field(strict=True, ge=1, le=MAX_LMS_FILE_BYTES)
    modified: UtcTimestamp
    digest: Sha256Hex | None = Field(description="SHA-256 of the file bytes when the bridge knows it.")

    @model_validator(mode="after")
    def _extension_matches_type(self) -> "LmsAttachment":
        stem, dot, extension = self.file_name.rpartition(".")
        if not dot or not stem or LMS_FILE_CONTENT_TYPES.get(extension.lower()) != self.content_type:
            raise ValueError("LMS attachment extension does not match its content type")
        return self


class LmsLessonContent(_Contract):
    """``lms_lesson_content``: one lesson's body and its indexable attachments.

    ``body_html`` carries the lesson body in ``body_format`` (``markdown`` and
    ``html`` from ``Course Lesson.body``; ``editorjs_text`` is the paragraph text
    the bridge extracts from the EditorJS ``content`` field).  ``body_digest`` is
    the SHA-256 of ``body_html`` encoded as UTF-8, and is checked here.
    """

    contract_version: Literal["lms-read-v1"]
    lesson: LmsName
    course: LmsName
    chapter: LmsName
    modified: UtcTimestamp
    body_html: str = Field(
        max_length=MAX_LESSON_BODY_BYTES,
        description=f"At most {MAX_LESSON_BODY_BYTES} bytes as UTF-8.",
    )
    body_format: Literal["markdown", "html", "editorjs_text"]
    body_digest: Sha256Hex
    attachments: tuple[LmsAttachment, ...] = Field(max_length=MAX_LESSON_ATTACHMENTS)

    @model_validator(mode="after")
    def _body_is_bounded_and_digested(self) -> "LmsLessonContent":
        encoded = self.body_html.encode("utf-8")
        if len(encoded) > MAX_LESSON_BODY_BYTES:
            raise ValueError("LMS lesson body exceeds the byte limit")
        if hashlib.sha256(encoded).hexdigest() != self.body_digest:
            raise ValueError("LMS lesson body digest does not match the body")
        files = [attachment.file for attachment in self.attachments]
        if len(set(files)) != len(files):
            raise ValueError("an LMS lesson must not list an attachment twice")
        return self


class LmsSyncNotice(_Contract):
    """One ``doc_events`` change the bridge posts after commit (T13).

    A ``File`` notice is sent only for a file attached to a ``Course Lesson``.
    The notice is a hint: the API re-reads through the signed read methods and
    never trusts it for content.
    """

    doctype: Literal["Course Lesson", "Course Chapter", "LMS Course", "File"]
    name: LmsName
    event: Literal["insert", "update", "delete"]
    modified: UtcTimestamp


class LmsIdentityExtension(_Contract):
    """The field ``library_identity`` adds: the student's ``LMS Enrollment`` courses.

    The identity response keeps its existing fields; T5 adds ``lms_course_ids``
    (``LMS Course`` names, sorted, bounded like ``course_source_ids``) and maps
    them to ``lms_course_ref`` on our side.  ``library_access.py`` is T5's.
    """

    lms_course_ids: tuple[LmsName, ...] = Field(max_length=MAX_LMS_COURSE_IDS)

    @model_validator(mode="after")
    def _unique_ids(self) -> "LmsIdentityExtension":
        _unique(self.lms_course_ids, "lms_course_ids")
        return self


class LmsCatalogRequest(_Contract):
    """Body of the signed ``lms_catalog`` call; ``owner_user_id`` equals the signed owner claim."""

    owner_user_id: LmsSyncPrincipal
    cursor: LmsCursor | None = None


class LmsLessonContentRequest(_Contract):
    """Body of the signed ``lms_lesson_content`` call."""

    owner_user_id: LmsSyncPrincipal
    lesson: LmsName


class LmsFileRequest(_Contract):
    """Body of the signed ``lms_file`` call; ``file`` must be a listed lesson attachment."""

    owner_user_id: LmsSyncPrincipal
    file: LmsName


LMS_CONTRACT_MODELS: tuple[type[BaseModel], ...] = (
    LmsNode,
    LmsCatalogPage,
    LmsAttachment,
    LmsLessonContent,
    LmsSyncNotice,
    LmsIdentityExtension,
    LmsCatalogRequest,
    LmsLessonContentRequest,
    LmsFileRequest,
)


def lms_contract_json_schemas() -> dict[str, dict[str, Any]]:
    """The published JSON Schema of every contract model, keyed by model name."""

    return {model.__name__: model.model_json_schema() for model in LMS_CONTRACT_MODELS}
