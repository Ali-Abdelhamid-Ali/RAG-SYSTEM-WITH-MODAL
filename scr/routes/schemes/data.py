"""Schemas for a student's private file catalog."""

from pydantic import BaseModel, ConfigDict, Field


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
