"""Bounded response and command schemas for the isolated academic library."""

from uuid import UUID

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class LibraryNodeResponse(BaseModel):
    id: UUID
    local_alias: str
    kind: str
    title: str
    display_title: str | None = None
    parent_id: UUID | None = None
    course_ref: str | None = None


class LibraryTreeResponse(BaseModel):
    items: list[LibraryNodeResponse] = Field(default_factory=list)


class LibraryChapterCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    course_ref: str = Field(min_length=1, max_length=255)
    parent_alias: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=512)


class LibraryDisplayTitleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=512)


class LibraryResourceResponse(BaseModel):
    id: UUID
    scope: str
    course_ref: str
    chapter_ref: str | None = None
    title: str
    publication_state: str
    active_version_id: UUID | None = None
    created_at: str


class LibraryResourceListResponse(BaseModel):
    items: list[LibraryResourceResponse] = Field(default_factory=list)


class LibraryVersionResponse(BaseModel):
    id: UUID
    version_number: int
    state: str
    source_name: str | None = None
    source_media_type: str | None = None
    source_kind: str
    indexed: bool
    created_at: str


class LibraryVersionListResponse(BaseModel):
    items: list[LibraryVersionResponse] = Field(default_factory=list)


class LibraryVersionPreviewSourceSpanResponse(BaseModel):
    page: int | None = None
    start: int
    end: int


class LibraryVersionPreviewChunkResponse(BaseModel):
    index: int
    text: str
    page: int | None = None
    pages: list[int] = Field(default_factory=list)
    source_spans: list[LibraryVersionPreviewSourceSpanResponse] = Field(default_factory=list)
    token_count: int | None = None
    boundary_reason: str | None = None


class LibraryVersionPreviewResponse(BaseModel):
    resource_id: UUID
    version_id: UUID
    version_number: int
    state: str
    indexed: bool
    preview_text: str
    chunks: list[LibraryVersionPreviewChunkResponse] = Field(default_factory=list)
    truncated: bool = False
    chunking: dict[str, object] | None = None
    chunking_fingerprint: str | None = None


class LibraryWebStageRequest(BaseModel):
    """Public web-source metadata only; fetching occurs in the fenced worker."""

    model_config = ConfigDict(extra="forbid")

    course_ref: str = Field(min_length=1, max_length=255)
    chapter_ref: str = Field(min_length=1, max_length=255)
    # Required in an LMS course: the lesson the page belongs to.
    lesson_ref: str | None = Field(default=None, min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=512)
    url: AnyHttpUrl
    idempotency_key: str = Field(min_length=16, max_length=128)
    resource_id: UUID | None = None
