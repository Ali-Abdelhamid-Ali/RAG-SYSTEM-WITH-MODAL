"""Trusted contracts for the durable RAG-library core.

Routes construct these values only after parent authentication and academic
catalog validation.  The persistence layer deliberately receives no browser
identity or arbitrary ownership field.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import FrozenSet, Literal, get_args
from hashlib import sha256
import json
from urllib.parse import quote
from uuid import UUID

# The failure taxonomy is defined in ``scr/library_errors.py``, a leaf module
# with no first-party imports, because ``scr/prompt_budget.py`` -- technical
# infrastructure -- raises ``LibraryConflict`` and subclasses it as
# ``PromptBudgetExceeded``.  A type that infrastructure raises cannot be owned
# by a business slice without inverting the dependency rule and closing the
# ``scr.prompt_budget <-> scr.stores`` package cycle.  These are re-exported
# here, not redefined, so they remain the SAME class objects every existing
# importer, ``except`` clause and ``isinstance`` check already resolves.
from scr.library_errors import (  # noqa: F401
    LibraryAccessDenied,
    LibraryConflict,
    LibraryError,
    LibraryNotFound,
    LibrarySearchDeadlineExceeded,
)


LibraryScope = Literal["private", "public"]
OriginalRetention = Literal["private", "academic_ephemeral"]
#: The one index profile a new version is written with (release track D1).
IndexProfile = Literal["hybrid-v1"]
INDEX_PROFILE: IndexProfile = "hybrid-v1"
#: What a stored row may carry: ``dense-v1`` is historical and read-only (its
#: Qdrant collections were removed); it is never staged, indexed or searched.
StoredIndexProfile = Literal["dense-v1", "hybrid-v1"]
AcademicNodeKind = Literal["program", "year", "semester", "course", "chapter", "lesson"]
LmsResourceComponent = Literal["notes", "slides", "document", "video_transcript"]

#: Why a library operation refused (B4, release 2026-11-08): the
#: ``LibraryConflict.code`` a raise site names, which the worker stores as the
#: job's ``failure_code`` instead of one fixed ``library_contract``.  Every
#: code here is also a trace ``ingestion_failure_code``.
LibraryConflictCode = Literal[
    "library_contract",  # the default: an invariant with no more specific code
    "job_lease_stale",  # the job's fence moved (another worker owns it now)
    "source_metadata_invalid",  # the staged original's path/name/type is unusable
    "source_digest_mismatch",  # the staged original's bytes no longer match the version
    "no_indexable_text",  # extraction found no text to index
    "document_unsupported",  # an encrypted or structurally invalid document
    "document_too_large",  # an archive larger than the extraction limits
    "manifest_invalid",  # a retained extraction/chunk manifest failed validation
    "embedding_mismatch",  # the embedding count/shape does not match the chunks
    "index_profile_unsupported",  # no index for the version's profile on this worker
    "private_owner_missing",  # a private version without its owner
    "search_selection_too_large",  # more resources than RAVEN_LIBRARY_SEARCH_MAX_RESOURCES
    "search_inactive_version",  # a search met a version that is no longer active
    "search_lease_invalid",  # a malformed lease request
    "catalog_too_large",  # more courses than RAVEN_LIBRARY_CATALOG_MAX_COURSES
    "resource_being_deleted",  # a write to a resource on its way out (deletion_pending)
    "resource_deleted",  # a write to a resource already deleted (its tombstone)
    "idempotency_key_reused",  # a staging key already bound to a different request
    "duplicate_content",  # the same private file again (B3); never a failure
]
LIBRARY_CONFLICT_CODES: FrozenSet[str] = frozenset(get_args(LibraryConflictCode))


def library_failure_code(error: BaseException) -> str:
    """The durable ``failure_code`` of a library error (B4).

    A ``LibraryConflict`` names its own code when that code is in the closed
    vocabulary; every other error -- and an unknown code -- is
    ``library_contract``, so nothing outside the vocabulary is ever stored.
    """
    code = getattr(error, "code", None) if isinstance(error, LibraryConflict) else None
    return code if code in LIBRARY_CONFLICT_CODES else "library_contract"

# The closed academic node vocabulary.  ``lesson`` (M13, revision
# ``20261017_library_lms_content``) is an LMS ``Course Lesson`` and always sits
# directly below a ``chapter`` of the same course.  ``rag_library_nodes.kind``
# has no database CHECK, so this set is the whole rule.
ACADEMIC_NODE_KINDS: FrozenSet[str] = frozenset({"program", "year", "semester", "course", "chapter", "lesson"})
# The LMS component one public resource carries.  The database CHECK
# ``ck_rag_library_resources_component`` and
# ``scr.DB.models.rag_library.LMS_RESOURCE_COMPONENTS`` hold the same set.
LMS_RESOURCE_COMPONENTS: FrozenSet[str] = frozenset({"notes", "slides", "document", "video_transcript"})
# Library job kinds.  ``lms_sync`` is reserved for the LMS sync worker (T12);
# a version-bound ``enqueue_job`` still accepts only the three version kinds,
# because ``rag_library_jobs`` binds every row to one resource version and a
# worker that cannot run a kind must never be handed one.
VERSION_JOB_KINDS: FrozenSet[str] = frozenset({"index", "reindex", "cleanup"})
LMS_SYNC_JOB_KIND = "lms_sync"
# ``rag_library_nodes.source_system`` of every node the LMS catalogue importer
# (``lms_import.py``, T11) owns.  An LMS node's title follows the LMS; every
# other importer's title is identity.
LMS_SOURCE_SYSTEM = "lms"
# ``rag_library_nodes.source_system`` of the programme tree the academic
# snapshot importer (``academic_snapshot.py``) builds.  ``link_lms_course``
# binds an LMS key only to programme course nodes of this importer.
ACADEMIC_SNAPSHOT_SOURCE_SYSTEM = "motc"
LIBRARY_JOB_KINDS: FrozenSet[str] = VERSION_JOB_KINDS | {LMS_SYNC_JOB_KIND}
# ``approved_by_user_id`` of a version the LMS sync published by itself
# (decision ق-D: LMS content is published automatically once its index is
# verified; an uploaded file still needs a moderator).  Also the
# ``owner_user_id`` of the sync's system actor.
LMS_SYNC_APPROVER = "lms-sync"
# How a claimed version is extracted.  ``lms_tolerant`` (decision ق-K) skips
# an unreadable page instead of refusing the whole file; it is chosen by the
# core for an LMS-mirrored resource only, never by a caller.
ExtractionPolicy = Literal["strict", "lms_tolerant"]
# The version of the ``lms_tolerant`` extraction policy: the loaders' page
# and file thresholds (``scr/stores/documents/extraction.py``) and what they
# accept.  Bump it whenever a change there could turn a refusal into an
# acceptance: every LMS version records it (its extraction manifest on
# success, a refusal record on an extraction refusal), and the next sync
# stages again every LMS resource whose latest attempt was refused under an
# older version, even though its LMS content did not change (M13 F3).
#
#   1  the T12 policy (no record: every refusal made before F3 counts as 1)
#   2  the 100-letter file floor applies only when pages were left out
#      (T17, ``bc01409``)
#   3  presentations: legacy ``.ppt``, speaker notes and OCR of slide
#      pictures; a picture-only PDF page is left out (2026-11-16)
LMS_EXTRACTION_POLICY_VERSION = 3
# The ``failure_code`` of an extraction refusal: the closed
# ``DocumentExtractionRejected`` codes (pinned equal by a test).  Only these
# are retried after a policy change; a fetch, embedding or contract failure
# has its own retry rule in the sync.
LMS_EXTRACTION_FAILURE_CODES: FrozenSet[str] = frozenset({
    "extraction_rejected",
    "extraction_invalid_document",
    "extraction_unsupported_content",
    "extraction_resource_limit",
    "extraction_timeout",
    "extraction_quality_uncertain",
    "extraction_needs_review",
})
# ``format`` of the record the core keeps on an LMS version whose extraction
# was refused (``rag_library_versions.extraction_manifest``).  It holds no
# text and no chunk: only the policy, its version, the failure code and an
# operator's retry request.  It is never a retained extraction snapshot.
LMS_EXTRACTION_REFUSAL_FORMAT = "library-extraction-refusal-v1"


@dataclass(frozen=True, slots=True)
class LibraryActor:
    """Identity and course grants already verified by the parent platform."""

    owner_user_id: str
    roles: FrozenSet[str]
    allowed_course_refs: FrozenSet[str]
    #: B10 (release 2026-11-08): which account under this user name the
    #: identity source proved -- ``identity_epoch_digest`` of the user's
    #: creation time.  A deleted account re-created with the same e-mail has
    #: another epoch and never reads the old account's private files.
    #: ``None`` when the identity source does not say (development).
    identity_epoch: str | None = None

    def owns_private_epoch(self, resource_epoch: str | None) -> bool:
        """Whether a private row of this user name belongs to this account (B10).

        A row stored before B10 (``None``) belongs to whoever holds the name
        until ``tools/library_backfill_identity_epoch.py`` fills it.
        """
        return resource_epoch is None or resource_epoch == self.identity_epoch

    def is_moderator(self) -> bool:
        # The parent resolver normalizes the one authoritative role.  Do not
        # treat adjacent administrative roles as publication authority here.
        return "moderator" in self.roles

    def permits_course(self, course_ref: str) -> bool:
        return course_ref in self.allowed_course_refs


@dataclass(frozen=True, slots=True)
class AcademicNodeInput:
    source_system: str
    source_id: str
    local_alias: str
    kind: AcademicNodeKind
    title: str
    # Parent-program context makes a reused source Course identifier distinct.
    source_context: str = ""
    course_source_id: str | None = None
    parent_alias: str | None = None
    course_ref: str | None = None
    # A study level (for example 1..5), never a calendar academic year.
    study_level: int | None = None
    semester_ref: str | None = None
    # LMS catalogue facts; all ``None`` for a node that is not from the LMS.
    # ``lms_course_ref`` is ``canonical_lms_course_ref(<LMS Course name>)``:
    # identity, set once.  The other three are refreshed by a re-import.
    sort_order: int | None = None
    source_modified: datetime | None = None
    source_digest: str | None = None
    lms_course_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ResourceDraft:
    scope: LibraryScope
    course_ref: str
    chapter_ref: str | None
    title: str
    original_digest: str
    retention: OriginalRetention
    idempotency_key: str | None = None
    request_digest: str | None = None
    # LMS content only (public scope).  ``lms_source_key`` is
    # ``Course Lesson:<name>:body`` or ``File:<name>`` and is unique across
    # the library, so a re-sync finds the same resource.
    component: LmsResourceComponent | None = None
    lesson_ref: str | None = None
    lms_source_key: str | None = None
    source_digest: str | None = None
    source_modified: datetime | None = None
    #: B3: a private file's content identity (``private_content_key``).
    private_content_key: str | None = None


def identity_epoch_digest(*, owner_user_id: str, created: str) -> str:
    """``sha256(owner|creation)``: one account under one user name (B10)."""
    if not all(isinstance(value, str) and value.strip() for value in (owner_user_id, created)):
        raise LibraryConflict("identity epoch input is invalid")
    return sha256(f"{owner_user_id}|{created.strip()}".encode("utf-8")).hexdigest()


def private_content_key(*, owner_user_id: str, course_ref: str, original_digest: str) -> str:
    """``sha256(owner|course|original digest)``: the same file of one student in one course (B3)."""
    if not all(isinstance(value, str) and value for value in (owner_user_id, course_ref, original_digest)):
        raise LibraryConflict("private content key input is invalid")
    return sha256("|".join((owner_user_id, course_ref, original_digest)).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class VersionDraft:
    """Worker-produced extraction data for a source-staged version."""

    extracted_text: str
    text_digest: str
    extraction_manifest: str | None = None


@dataclass(frozen=True, slots=True)
class SourceVersionDraft:
    """HTTP-stage metadata only; source bytes are never extracted in HTTP."""

    original_relative_path: str | None
    original_digest: str | None
    source_name: str
    source_media_type: str
    source_kind: Literal["file", "url"] = "file"
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimedLibraryJob:
    id: UUID
    #: ``None`` only for an ``lms_sync`` job, which targets no version.
    resource_id: UUID | None
    version_id: UUID | None
    kind: str
    lease_fence: int
    attempts: int
    request_id: str | None = None
    trace_id: str | None = None
    traceparent: str | None = None
    #: An ``lms_sync`` job's scope (``LmsSyncTargets``); ``None`` = everything.
    lms_sync_targets: "LmsSyncTargets | None" = None
    #: An ``lms_sync`` job's operator switches (C2); ``None`` = all off.
    lms_sync_options: "LmsSyncOptions | None" = None
    #: Tracing coverage (2026-11-01): the durable ``rag_library_jobs`` times
    #: and the claim time, for the ingestion trace's ``queue_wait``.  Read by
    #: nothing else.
    created_at: datetime | None = None
    available_at: datetime | None = None
    claimed_at: datetime | None = None


_MAX_LMS_DOCUMENT_NAME = 140


def _lms_document_name(value: object) -> str:
    """A Frappe document name as the LMS contract allows it (never echoed in errors)."""

    if (
        not isinstance(value, str) or not value or len(value) > _MAX_LMS_DOCUMENT_NAME
        or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise LibraryConflict("LMS sync target name is invalid")
    return value


@dataclass(frozen=True, slots=True)
class LmsSyncTargets:
    """What one ``lms_sync`` job re-reads, by LMS document name.

    ``None`` in place of a value of this class means the whole catalogue.
    The catalogue itself is always re-imported (it is the only complete view,
    so withdrawals are decided against it); the targets only bound which
    lessons' bodies and attachments are fetched again.  Names only: never a
    title, a body or a student's identity.
    """

    courses: FrozenSet[str] = frozenset()
    chapters: FrozenSet[str] = frozenset()
    lessons: FrozenSet[str] = frozenset()
    files: FrozenSet[str] = frozenset()

    def __post_init__(self) -> None:
        for field_name in ("courses", "chapters", "lessons", "files"):
            values = getattr(self, field_name)
            if not isinstance(values, frozenset):
                raise LibraryConflict("LMS sync targets are invalid")
            for value in values:
                _lms_document_name(value)
        if self.size() > MAX_LMS_SYNC_TARGET_NAMES:
            raise LibraryConflict("LMS sync targets are too many")

    def size(self) -> int:
        return len(self.courses) + len(self.chapters) + len(self.lessons) + len(self.files)

    def merged(self, other: "LmsSyncTargets") -> "LmsSyncTargets | None":
        """The union of two scopes, or ``None`` (everything) past the name cap."""

        union = (
            self.courses | other.courses, self.chapters | other.chapters,
            self.lessons | other.lessons, self.files | other.files,
        )
        if sum(len(values) for values in union) > MAX_LMS_SYNC_TARGET_NAMES:
            return None
        return LmsSyncTargets(*union)

    def to_json(self) -> str:
        return json.dumps(
            {name: sorted(getattr(self, name)) for name in ("courses", "chapters", "lessons", "files")},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: str | None) -> "LmsSyncTargets | None":
        if raw is None:
            return None
        try:
            document = json.loads(raw)
        except (TypeError, ValueError) as error:
            raise LibraryConflict("LMS sync targets are invalid") from error
        names = ("chapters", "courses", "files", "lessons")
        if not isinstance(document, dict) or sorted(document) != list(names):
            raise LibraryConflict("LMS sync targets are invalid")
        values = {}
        for name in names:
            items = document[name]
            if not isinstance(items, list) or len(set(items)) != len(items) or any(not isinstance(item, str) for item in items):
                raise LibraryConflict("LMS sync targets are invalid")
            values[name] = frozenset(items)
        return cls(**values)


#: More names than this in one ``lms_sync`` job are read as "everything".
MAX_LMS_SYNC_TARGET_NAMES = 500


@dataclass(frozen=True, slots=True)
class LmsSyncOptions:
    """Operator switches of one ``lms_sync`` job (release 2026-11-08, C2).

    * ``confirm_mass_withdrawal`` -- the operator confirms that the mass
      withdrawal circuit breaker refusing this run is intended.
    * ``force_restage`` -- stage every lesson resource again although its
      digest did not change (a re-index after an embedding-text change).

    Stored as ``rag_library_jobs.lms_sync_options`` (NULL = both off).  Flags
    only: never a name, a title or content.
    """

    confirm_mass_withdrawal: bool = False
    force_restage: bool = False

    def __post_init__(self) -> None:
        if type(self.confirm_mass_withdrawal) is not bool or type(self.force_restage) is not bool:
            raise LibraryConflict("LMS sync options are invalid")

    def any(self) -> bool:
        return self.confirm_mass_withdrawal or self.force_restage

    def merged(self, other: "LmsSyncOptions") -> "LmsSyncOptions":
        """OR of two sets: a request never loses a switch an earlier one set."""

        return LmsSyncOptions(
            self.confirm_mass_withdrawal or other.confirm_mass_withdrawal,
            self.force_restage or other.force_restage,
        )

    def to_json(self) -> str:
        return json.dumps(
            {"confirm_mass_withdrawal": self.confirm_mass_withdrawal, "force_restage": self.force_restage},
            sort_keys=True, separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, raw: str | None) -> "LmsSyncOptions | None":
        if raw is None:
            return None
        try:
            document = json.loads(raw)
        except (TypeError, ValueError) as error:
            raise LibraryConflict("LMS sync options are invalid") from error
        if not isinstance(document, dict) or sorted(document) != ["confirm_mass_withdrawal", "force_restage"]:
            raise LibraryConflict("LMS sync options are invalid")
        return cls(document["confirm_mass_withdrawal"], document["force_restage"])


@dataclass(frozen=True, slots=True)
class LibraryCorrelation:
    """Server-established request lineage, never browser-supplied raw fields."""

    request_id: str | None = None
    trace_id: str | None = None
    traceparent: str | None = None


@dataclass(frozen=True, slots=True)
class SearchLease:
    id: UUID
    resource_id: UUID
    version_id: UUID
    holder: str


def canonical_course_ref(program: str, study_level: int, semester_ref: str, source_course_id: str) -> str:
    """Stable opaque course key; components are encoded before joining."""
    if not isinstance(study_level, int) or isinstance(study_level, bool) or not 0 <= study_level <= 20:
        raise LibraryConflict("study level is invalid")
    fields = (program, semester_ref, source_course_id)
    if any(not isinstance(value, str) or not value.strip() or len(value) > 255 or any(ord(char) < 32 for char in value) for value in fields):
        raise LibraryConflict("course reference component is invalid")
    # Keep the database grant key bounded even for long Arabic program names.
    # Raw source fields remain durable on the imported node for explanation.
    encoded = "\x1f".join((quote(program, safe=""), str(study_level), quote(semester_ref, safe=""), quote(source_course_id, safe="")))
    return "course/" + sha256(encoded.encode("utf-8")).hexdigest()


def canonical_lms_course_ref(lms_course: str) -> str:
    """Stable opaque key for one LMS Course, whatever programmes list it (ق7).

    ``canonical_course_ref`` is per (programme, level, semester, course), so
    binding LMS content to it would index each lesson once per programme.
    This key is the LMS Course ``name`` alone; it has its own ``lms-course/``
    prefix so it can never equal a programme-scoped ``course/`` key.
    """
    if not isinstance(lms_course, str) or not lms_course.strip() or len(lms_course) > 255 or any(ord(char) < 32 for char in lms_course):
        raise LibraryConflict("LMS course reference component is invalid")
    return "lms-course/" + sha256(quote(lms_course, safe="").encode("utf-8")).hexdigest()


_LMS_COURSE_REF_PREFIX = "lms-course/"


def is_lms_course_ref(value: object) -> bool:
    """Exactly the shape ``canonical_lms_course_ref`` produces.

    ``lms-course/`` plus 64 lowercase hex characters: a free-text value would
    become an immutable identity, and could collide with a ``course/`` key in
    the title lookups that match either column.
    """
    if not isinstance(value, str) or not value.startswith(_LMS_COURSE_REF_PREFIX):
        return False
    digest = value[len(_LMS_COURSE_REF_PREFIX):]
    return len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)


def is_lms_source_key(value: object) -> bool:
    """``Course Lesson:<name>:body`` or ``File:<name>``, at most 255 characters.

    The name is a Frappe document name: non-blank, no control character, no
    surrounding whitespace (``utf8mb4_unicode_ci`` ignores trailing spaces, so
    ``"x "`` and ``"x"`` would be one key to MariaDB and two to Python).
    """
    if not isinstance(value, str) or len(value) > 255:
        return False
    if value.startswith("Course Lesson:") and value.endswith(":body"):
        name = value[len("Course Lesson:"):-len(":body")]
    elif value.startswith("File:"):
        name = value[len("File:"):]
    else:
        return False
    return bool(name) and name == name.strip() and not any(ord(char) < 32 or ord(char) == 127 for char in name)


@dataclass(frozen=True, slots=True)
class ClaimedIndexContext:
    job_id: UUID
    lease_fence: int
    resource_id: UUID
    version_id: UUID
    scope: LibraryScope
    owner_user_id: str | None
    course_ref: str
    chapter_ref: str | None
    version_number: int
    original_relative_path: str | None
    original_digest: str | None
    source_name: str
    source_media_type: str
    source_kind: Literal["file", "url"]
    source_url: str | None
    extracted_text: str | None
    text_digest: str | None
    extraction_manifest: str | None
    # Server-selected index mapping; the worker must never derive a physical
    # collection from a browser/API value.
    index_profile: StoredIndexProfile = INDEX_PROFILE
    # LMS placement and display titles, copied into the Qdrant payload
    # (``PAYLOAD_VERSION`` 2).  The titles are for display and the prompt
    # only; no filter or authorization decision may read them.
    lesson_ref: str | None = None
    component: str | None = None
    resource_title: str | None = None
    lesson_title: str | None = None
    course_title: str | None = None
    #: ``lms_tolerant`` for an LMS-mirrored resource (decision ق-K), set by
    #: the core from ``lms_source_key``; ``strict`` for every upload.
    extraction_policy: ExtractionPolicy = "strict"
    #: Tracing coverage (2026-11-01): the resource's own title whatever its
    #: scope, for the ingestion trace only.  ``resource_title`` above stays
    #: ``None`` for a private upload so the title never reaches Qdrant; this
    #: field is never copied into a payload.
    trace_title: str | None = None
    #: B6: the display title of the resource's chapter, for the embedding
    #: text's context header only (never a filter or authorization input).
    chapter_title: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimedCleanupContext:
    job_id: UUID
    lease_fence: int
    resource_id: UUID
    version_id: UUID
    scope: LibraryScope
    course_ref: str
    version_number: int
    indexed_text_digest: str | None
    original_relative_path: str | None
    original_retention: OriginalRetention = "private"
    index_profile: StoredIndexProfile = INDEX_PROFILE
    original_digest: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryVersionPreview:
    resource_id: UUID
    version_id: UUID
    version_number: int
    state: str
    text_digest: str | None
    indexed: bool
    preview_text: str
    chunks: tuple["LibraryVersionPreviewChunk", ...] = ()
    truncated: bool = False
    chunking: dict[str, object] | None = None
    chunking_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryVersionPreviewSourceSpan:
    page: int | None
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class LibraryVersionPreviewChunk:
    index: int
    text: str
    page: int | None
    pages: tuple[int, ...]
    source_spans: tuple[LibraryVersionPreviewSourceSpan, ...]
    token_count: int | None = None
    boundary_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryPrivateResourceItem:
    """Route-safe private-file metadata; content and storage paths stay hidden."""

    resource_id: UUID
    active_version_id: UUID | None
    course_ref: str
    chapter_ref: str | None
    title: str
    state: str
    source_name: str | None
    source_media_type: str | None
    created_at: datetime
    token_count: int | None = None
    original_size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class LibraryPrivateResourcePage:
    items: tuple[LibraryPrivateResourceItem, ...]
    next_cursor: tuple[datetime, UUID] | None


def validate_relative_original_path(value: str) -> str:
    """Accept only a normalized relative storage path, never a host path."""

    if not isinstance(value, str) or not value or len(value) > 512:
        raise LibraryConflict("original path is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or path == PurePosixPath("."):
        raise LibraryConflict("original path escapes library storage")
    normalized = path.as_posix()
    if normalized.startswith("./"):
        raise LibraryConflict("original path is not canonical")
    return normalized
