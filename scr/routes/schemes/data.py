"""Schemas for a student's private file catalog and ingestion commands."""

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class WebIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The isolated library binds course/idempotency metadata under its service
    # signature.  The legacy ``chat_id`` field was removed on 2026-10-06 with
    # the parent-catalog branch that read it; the bridge never sent it.
    url: AnyHttpUrl
    course_ref: str | None = Field(default=None, min_length=1, max_length=255)
    chapter_ref: str | None = Field(default=None, min_length=1, max_length=255)
    title: str | None = Field(default=None, min_length=1, max_length=512)
    idempotency_key: str | None = Field(default=None, min_length=16, max_length=128)


class PrivateFileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    file_id: str
    filename: str
    token_count: int | None = None
    storage_mode: str
    created_at: str
    status: str
    source_size_bytes: int | None = None
    content_type: str | None = None
    origin_chat_id: str | None = None


class PrivateFileListResponse(BaseModel):
    items: list[PrivateFileResponse] = Field(default_factory=list)
    next_cursor: str | None = None
    total: int | None = None
