"""Schemas for a student's private file catalog and ingestion commands."""

from typing import Any

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class WebIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str = Field(min_length=1, max_length=128)
    url: AnyHttpUrl


class PrivateFileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    file_id: str
    filename: str
    token_count: int = 0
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

    @classmethod
    def from_catalog(cls, value: dict[str, Any]) -> "PrivateFileListResponse":
        return cls(
            items=value.get("items", value.get("files", [])),
            next_cursor=value.get("next_cursor"),
            total=value.get("total"),
        )
