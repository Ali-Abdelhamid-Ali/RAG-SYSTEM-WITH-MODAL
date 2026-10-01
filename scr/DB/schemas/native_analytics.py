"""Strict internal inputs for Raven-native analytics rows.

Native Raven identifiers and transcript text are never deserialized here.  The
server-side source resolver supplies those separately as ``VerifiedRavenSource``
objects after Raven ACL checks.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..validation import (
    VALID_CHAT_EVENT_TYPES,
    VALID_MESSAGE_FEEDBACK_VALUES,
    validate_analytics_choice,
    validate_analytics_detail,
    validate_analytics_identifier,
    validate_bounded_identifier,
    validate_uuid,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NativeChatEventCreate(_StrictModel):
    event_id: UUID
    ui_session_id: UUID
    event_type: str

    @field_validator("event_id", "ui_session_id")
    @classmethod
    def _id(cls, value: UUID, info) -> UUID:
        return validate_uuid(value, info.field_name)

    @field_validator("event_type")
    @classmethod
    def _event_type(cls, value: str) -> str:
        return validate_analytics_choice(value, "event_type", VALID_CHAT_EVENT_TYPES)


class NativeMessageFeedbackUpsert(_StrictModel):
    feedback: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    suggested_answer: str | None = None

    @field_validator("feedback")
    @classmethod
    def _feedback(cls, value: str | None) -> str | None:
        return None if value is None else validate_analytics_choice(value, "feedback", VALID_MESSAGE_FEEDBACK_VALUES)

    @field_validator("reason_code")
    @classmethod
    def _reason(cls, value: str | None) -> str | None:
        return validate_bounded_identifier(value, "reason_code", 64)

    @field_validator("detail")
    @classmethod
    def _detail(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)

    @field_validator("suggested_answer")
    @classmethod
    def _suggested_answer(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)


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
