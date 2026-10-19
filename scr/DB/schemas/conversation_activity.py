"""Strict internal inputs for native conversation activity: UI events and feedback.

Native Raven identifiers and transcript text are never deserialized here.  The
server-side source resolver supplies those separately as ``VerifiedRavenSource``
objects after Raven ACL checks.  ``chat_events`` and ``message_feedback`` belong
to the ``conversation`` slice; these contracts moved here from
``schemas/native_analytics.py`` on 2026-10-11 (the user's decision ق-ل) and are
unchanged.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from scr.DB.validation import (
    VALID_CHAT_EVENT_TYPES,
    VALID_MESSAGE_FEEDBACK_VALUES,
    validate_analytics_choice,
    validate_analytics_detail,
    validate_feedback_reason_code,
    validate_feedback_suggested_answer,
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
    native_source_revision: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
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
        return validate_feedback_reason_code(value)

    @field_validator("detail")
    @classmethod
    def _detail(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)

    @field_validator("suggested_answer")
    @classmethod
    def _suggested_answer(cls, value: str | None) -> str | None:
        return validate_feedback_suggested_answer(value)
