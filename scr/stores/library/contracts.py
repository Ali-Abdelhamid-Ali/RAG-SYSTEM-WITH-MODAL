"""Trusted contracts for the durable RAG-library core.

Routes construct these values only after parent authentication and academic
catalog validation.  The persistence layer deliberately receives no browser
identity or arbitrary ownership field.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath
from typing import FrozenSet, Literal
from hashlib import sha256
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
)


LibraryScope = Literal["private", "public"]
OriginalRetention = Literal["private", "academic_ephemeral"]
IndexProfile = Literal["dense-v1", "hybrid-v1"]


@dataclass(frozen=True, slots=True)
class LibraryActor:
    """Identity and course grants already verified by the parent platform."""

    owner_user_id: str
    roles: FrozenSet[str]
    allowed_course_refs: FrozenSet[str]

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
    kind: Literal["program", "year", "semester", "course", "chapter"]
    title: str
    # Parent-program context makes a reused source Course identifier distinct.
    source_context: str = ""
    course_source_id: str | None = None
    parent_alias: str | None = None
    course_ref: str | None = None
    # A study level (for example 1..5), never a calendar academic year.
    study_level: int | None = None
    semester_ref: str | None = None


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
    resource_id: UUID
    version_id: UUID
    kind: str
    lease_fence: int
    attempts: int
    request_id: str | None = None
    trace_id: str | None = None
    traceparent: str | None = None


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
    index_profile: IndexProfile = "dense-v1"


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
    index_profile: IndexProfile = "dense-v1"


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


@dataclass(frozen=True, slots=True)
class LibraryPrivateDownload:
    """Internal application-service authorization; never serialize its path."""

    resource_id: UUID
    version_id: UUID
    relative_path: str
    source_name: str
    source_media_type: str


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
