"""Strict internal inputs for Raven-native analytics rows (training drafts).

The event and feedback inputs moved to ``schemas/conversation_activity.py`` on
2026-10-11: ``chat_events`` and ``message_feedback`` belong to ``conversation``.

Native Raven identifiers and transcript text are never deserialized here.  The
server-side source resolver supplies those separately as ``VerifiedRavenSource``
objects after Raven ACL checks.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..validation import (
    validate_analytics_identifier,
    validate_uuid,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NativeTrainingDraftCreate(_StrictModel):
    dataset_version: str = Field(min_length=1, max_length=64)
    model_run_id: UUID
    source_feedback_id: UUID | None = None
    use_suggested_answer: bool = False

    @field_validator("dataset_version")
    @classmethod
    def _dataset_version(cls, value: str) -> str:
        return validate_analytics_identifier(value, "dataset_version", nullable=False)  # type: ignore[return-value]

    @field_validator("model_run_id", "source_feedback_id")
    @classmethod
    def _id(cls, value: UUID | None, info) -> UUID | None:
        return None if value is None else validate_uuid(value, info.field_name)
