"""Strict transport contracts for RAG chat analytics persistence.

The ``model_runs`` contracts (``ModelRunStart``, ``ModelRunFinish``,
``ModelRunRead`` and their parts) moved to ``schemas/model_run.py`` on
2026-10-11: ``model_runs`` belongs to the ``answering`` slice.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ..models.base import normalize_utc
from ..validation import (
    VALID_CHAT_EVENT_TYPES,
    VALID_MESSAGE_FEEDBACK_VALUES,
    validate_analytics_choice,
    validate_analytics_detail,
    validate_feedback_reason_code,
    validate_feedback_suggested_answer,
    validate_non_negative_int,
    validate_text_content,
    validate_uuid,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ChatEventCreate(_StrictModel):
    event_id: UUID
    chat_id: UUID
    ui_session_id: UUID
    event_type: str

    @field_validator("event_id", "chat_id", "ui_session_id")
    @classmethod
    def _validate_ids(cls, value: UUID, info) -> UUID:
        return validate_uuid(value, info.field_name)

    @field_validator("event_type")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        return validate_analytics_choice(value, "event_type", VALID_CHAT_EVENT_TYPES)


class MessageFeedbackUpsert(_StrictModel):
    chat_id: UUID
    message_id: UUID
    feedback: str | None = None
    reason_code: str | None = None
    detail: str | None = None
    suggested_answer: str | None = None

    @field_validator("chat_id", "message_id")
    @classmethod
    def _validate_ids(cls, value: UUID, info) -> UUID:
        return validate_uuid(value, info.field_name)

    @field_validator("feedback")
    @classmethod
    def _validate_feedback(cls, value: str | None) -> str | None:
        return None if value is None else validate_analytics_choice(value, "feedback", VALID_MESSAGE_FEEDBACK_VALUES)

    @field_validator("reason_code")
    @classmethod
    def _validate_reason_code(cls, value: str | None) -> str | None:
        return validate_feedback_reason_code(value)

    @field_validator("detail")
    @classmethod
    def _validate_detail(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)

    @field_validator("suggested_answer")
    @classmethod
    def _validate_suggested_answer(cls, value: str | None) -> str | None:
        return validate_feedback_suggested_answer(value)


class TrainingExampleReview(_StrictModel):
    review_state: Literal["approved", "rejected"]
    expected_review_version: int

    @field_validator("expected_review_version")
    @classmethod
    def _validate_version(cls, value: int) -> int:
        return validate_non_negative_int(value, "expected_review_version")  # type: ignore[return-value]


class TrainingExampleEdit(_StrictModel):
    """A reviewed correction changes only the curated target snapshot."""

    completion_snapshot: str
    expected_review_version: int

    @field_validator("completion_snapshot")
    @classmethod
    def _validate_completion(cls, value: str) -> str:
        return validate_text_content(value)

    @field_validator("expected_review_version")
    @classmethod
    def _validate_version(cls, value: int) -> int:
        return validate_non_negative_int(value, "expected_review_version")  # type: ignore[return-value]


class AnalyticsWindow(_StrictModel):
    start_at: datetime
    end_at: datetime
    limit: int = 100

    @field_validator("start_at", "end_at")
    @classmethod
    def _normalize_window(cls, value: datetime) -> datetime:
        return normalize_utc(value)

    @field_validator("limit")
    @classmethod
    def _validate_limit(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
            raise ValueError("limit must be between 1 and 365")
        return value

    @model_validator(mode="after")
    def _validate_window(self):
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self
