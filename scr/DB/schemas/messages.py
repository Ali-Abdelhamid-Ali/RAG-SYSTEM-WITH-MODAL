"""Pydantic transport contracts for persisted messages."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from ..models.base import normalize_utc
from ..validation import (
    validate_feedback,
    validate_message_role,
    validate_model_used,
    validate_non_negative_int,
    validate_text_content,
    validate_uuid,
)


class MessageCreate(BaseModel):
    """Persistence input; the authenticated owner stays in server context."""

    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: UUID
    chat_id: UUID
    role: str
    content: str
    token_count: int | None = None
    response_time_ms: int | None = None
    model_used: str = ""
    error_flag: bool = False
    feedback: str | None = None

    @field_validator("message_id", "chat_id")
    @classmethod
    def _validate_ids(cls, value: UUID, info) -> UUID:
        return validate_uuid(value, info.field_name)

    @field_validator("role")
    @classmethod
    def _validate_role(cls, value: str) -> str:
        return validate_message_role(value)

    @field_validator("content")
    @classmethod
    def _validate_content(cls, value: str) -> str:
        return validate_text_content(value)

    @field_validator("token_count")
    @classmethod
    def _validate_token_count(cls, value: int | None) -> int | None:
        return validate_non_negative_int(value, "token_count", nullable=True)

    @field_validator("response_time_ms")
    @classmethod
    def _validate_response_time(cls, value: int | None) -> int | None:
        return validate_non_negative_int(value, "response_time_ms", nullable=True)

    @field_validator("model_used")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        return validate_model_used(value)

    @field_validator("feedback")
    @classmethod
    def _validate_optional_feedback(cls, value: str | None) -> str | None:
        return validate_feedback(value)


class MessageRead(BaseModel):
    """Public message snapshot with a UTC-aware timestamp."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    chat_id: UUID
    role: str
    content: str
    timestamp: datetime
    token_count: int | None
    response_time_ms: int | None
    model_used: str
    error_flag: bool
    feedback: str | None

    @field_validator("timestamp", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return normalize_utc(value)
