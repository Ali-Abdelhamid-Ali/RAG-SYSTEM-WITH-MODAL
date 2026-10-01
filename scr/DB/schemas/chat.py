"""Pydantic transport contracts for persisted chat headers."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from ..models.base import normalize_utc
from ..validation import validate_uuid


class ChatCreate(BaseModel):
    """The trusted server supplies a deterministic chat UUID, never an owner."""

    model_config = ConfigDict(extra="forbid", strict=True)

    chat_id: UUID

    @field_validator("chat_id")
    @classmethod
    def _validate_chat_id(cls, value: UUID) -> UUID:
        return validate_uuid(value, "chat_id")


class ChatRead(BaseModel):
    """Public chat snapshot with UTC-aware timestamps."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    title: str
    created_at: datetime
    last_message_at: datetime
    summary: str | None
    summary_token_count: int | None
    summary_through_message_id: UUID | None
    summary_version: int
    summary_updated_at: datetime | None
    total_tokens_used: int

    @field_validator("created_at", "last_message_at", "summary_updated_at", mode="before")
    @classmethod
    def _normalize_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return normalize_utc(value)
