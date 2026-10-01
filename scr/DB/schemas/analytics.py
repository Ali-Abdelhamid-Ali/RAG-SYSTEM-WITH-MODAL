"""Strict transport contracts for RAG chat analytics persistence."""

from __future__ import annotations

from datetime import datetime
from math import isfinite
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ..models.base import normalize_utc
from .raven_provenance import RavenMessageRef
from ..validation import (
    MAX_TEXT_BYTES,
    VALID_CHAT_EVENT_TYPES,
    VALID_MESSAGE_FEEDBACK_VALUES,
    VALID_MODEL_RUN_KINDS,
    VALID_MODEL_RUN_REVIEW_STATES,
    VALID_MODEL_RUN_USAGE_SOURCES,
    validate_analytics_choice,
    validate_bounded_identifier,
    validate_analytics_detail,
    validate_analytics_identifier,
    validate_non_negative_int,
    validate_text_content,
    validate_uuid,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


MAX_MODEL_RUN_PROMPT_MESSAGES = 64


class ModelRunPromptMessage(_StrictModel):
    """One rendered text message actually sent to the model gateway."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str

    @field_validator("content")
    @classmethod
    def _validate_content(cls, value: str) -> str:
        return validate_text_content(value)


class ModelRunRequestParameters(_StrictModel):
    """The small, safe subset of request settings sent to the gateway."""

    model: str
    max_tokens: int
    temperature: float | None = None

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        return validate_analytics_identifier(value, "model", nullable=False)  # type: ignore[return-value]

    @field_validator("max_tokens")
    @classmethod
    def _validate_max_tokens(cls, value: int) -> int:
        return validate_non_negative_int(value, "max_tokens")  # type: ignore[return-value]

    @field_validator("temperature")
    @classmethod
    def _validate_temperature(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not 0 <= value <= 2:
            raise ValueError("temperature must be a finite number from 0 through 2")
        return float(value)


class ModelRunInputAttachment(_StrictModel):
    """Metadata only for an attachment actually sent with a model request."""

    present: Literal[True]
    content_type: str
    name: str
    byte_count: int

    @field_validator("content_type")
    @classmethod
    def _validate_content_type(cls, value: str) -> str:
        return validate_bounded_identifier(value, "content_type", 128, nullable=False)  # type: ignore[return-value]

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return validate_bounded_identifier(value, "name", 255, nullable=False)  # type: ignore[return-value]

    @field_validator("byte_count")
    @classmethod
    def _validate_byte_count(cls, value: int) -> int:
        return validate_non_negative_int(value, "byte_count")  # type: ignore[return-value]


class ModelRunStart(_StrictModel):
    run_id: UUID
    # Legacy projection OR complete verified native provenance. Never both.
    chat_id: UUID | None = None
    native_ref: RavenMessageRef | None = None
    native_source_revision: int = 0
    invocation_kind: str
    provider: str
    configured_model: str
    logical_request_id: str | None = None
    prompt_version: str | None = None
    triggering_message_id: UUID | None = None
    prompt_messages: list[ModelRunPromptMessage] | None = None
    request_parameters: ModelRunRequestParameters | None = None
    input_attachment: ModelRunInputAttachment | None = None

    @field_validator("run_id", "chat_id", "triggering_message_id")
    @classmethod
    def _validate_ids(cls, value: UUID | None, info) -> UUID | None:
        return None if value is None else validate_uuid(value, info.field_name)

    @field_validator("native_source_revision")
    @classmethod
    def _validate_native_source_revision(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
            raise ValueError("native_source_revision must be a non-negative 32-bit integer")
        return value

    @field_validator("invocation_kind")
    @classmethod
    def _validate_kind(cls, value: str) -> str:
        return validate_analytics_choice(value, "invocation_kind", VALID_MODEL_RUN_KINDS)

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        return validate_bounded_identifier(value, "provider", 64, nullable=False)  # type: ignore[return-value]

    @field_validator("configured_model", "logical_request_id", "prompt_version")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info) -> str | None:
        return validate_analytics_identifier(value, info.field_name, nullable=info.field_name != "configured_model")

    @model_validator(mode="after")
    def _validate_request_snapshot(self):
        if (self.chat_id is None) == (self.native_ref is None):
            raise ValueError("exactly one of chat_id or native_ref is required")
        if self.native_ref is not None and self.triggering_message_id is not None:
            raise ValueError("native model runs cannot carry a projected triggering_message_id")
        if self.native_ref is None and self.native_source_revision != 0:
            raise ValueError("legacy model runs cannot carry native_source_revision")
        if (self.prompt_messages is None) != (self.request_parameters is None):
            raise ValueError("prompt_messages and request_parameters must be recorded together")
        if self.prompt_messages is not None:
            if not 1 <= len(self.prompt_messages) <= MAX_MODEL_RUN_PROMPT_MESSAGES:
                raise ValueError(f"prompt_messages must contain 1 through {MAX_MODEL_RUN_PROMPT_MESSAGES} items")
            if sum(len(message.content.encode("utf-8")) for message in self.prompt_messages) > MAX_TEXT_BYTES:
                raise ValueError("prompt_messages exceed the allowed aggregate size")
        return self


class ModelRunFinish(_StrictModel):
    outcome: Literal["succeeded", "failed", "cancelled", "uncertain"]
    gateway_request_id: str | None = None
    upstream_http_status: int | None = None
    failure_kind: str | None = None
    returned_model: str | None = None
    completed_at: datetime | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    usage_source: str | None = None
    finish_reason: str | None = None
    @field_validator("gateway_request_id", "returned_model")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info) -> str | None:
        return validate_analytics_identifier(value, info.field_name)

    @field_validator("failure_kind", "finish_reason")
    @classmethod
    def _validate_short_identifiers(cls, value: str | None, info) -> str | None:
        return validate_bounded_identifier(value, info.field_name, 64)

    @field_validator("upstream_http_status")
    @classmethod
    def _validate_status(cls, value: int | None) -> int | None:
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599):
            raise ValueError("upstream_http_status must be an HTTP status or None")
        return value

    @field_validator("latency_ms", "input_tokens", "output_tokens", "total_tokens", "cached_tokens")
    @classmethod
    def _validate_counts(cls, value: int | None, info) -> int | None:
        return validate_non_negative_int(value, info.field_name, nullable=True)

    @field_validator("usage_source")
    @classmethod
    def _validate_usage_source(cls, value: str | None) -> str | None:
        return None if value is None else validate_analytics_choice(value, "usage_source", VALID_MODEL_RUN_USAGE_SOURCES)

    @field_validator("completed_at")
    @classmethod
    def _normalize_completed_at(cls, value: datetime | None) -> datetime | None:
        return None if value is None else normalize_utc(value)

    @model_validator(mode="after")
    def _require_honest_usage_source(self):
        has_usage = any(value is not None for value in (self.input_tokens, self.output_tokens, self.total_tokens, self.cached_tokens))
        if has_usage and self.usage_source is None:
            raise ValueError("usage_source is required when provider usage is present")
        if self.usage_source == "unavailable" and has_usage:
            raise ValueError("unavailable usage_source cannot carry token values")
        return self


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
        return validate_bounded_identifier(value, "reason_code", 64)

    @field_validator("detail")
    @classmethod
    def _validate_detail(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)

    @field_validator("suggested_answer")
    @classmethod
    def _validate_suggested_answer(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_text_content(value)


class RetrievalResultCreate(_StrictModel):
    result_id: UUID
    provider: str
    collection_name: str
    chunk_id: str
    selected_rank: int
    document_id: str | None = None
    query_message_id: UUID | None = None
    vector_score: float | None = None
    reranker_score: float | None = None

    @field_validator("result_id", "query_message_id")
    @classmethod
    def _validate_ids(cls, value: UUID | None, info) -> UUID | None:
        return None if value is None else validate_uuid(value, info.field_name)

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, value: str) -> str:
        return validate_bounded_identifier(value, "provider", 64, nullable=False)  # type: ignore[return-value]

    @field_validator("collection_name", "chunk_id", "document_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info) -> str | None:
        return validate_analytics_identifier(value, info.field_name, nullable=info.field_name == "document_id")

    @field_validator("selected_rank")
    @classmethod
    def _validate_rank(cls, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1000:
            raise ValueError("selected_rank must be between 1 and 1000")
        return value

    @field_validator("vector_score", "reranker_score")
    @classmethod
    def _validate_scores(cls, value: float | None) -> float | None:
        if value is not None and (isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value)):
            raise ValueError("score must be finite or None")
        return None if value is None else float(value)


class TrainingExampleDraftCreate(_StrictModel):
    chat_id: UUID
    question_message_id: UUID
    answer_message_id: UUID
    dataset_version: str
    model_run_id: UUID | None = None
    source_feedback_id: UUID | None = None
    use_suggested_answer: bool = False

    @field_validator("chat_id", "question_message_id", "answer_message_id", "model_run_id", "source_feedback_id")
    @classmethod
    def _validate_ids(cls, value: UUID | None, info) -> UUID | None:
        return None if value is None else validate_uuid(value, info.field_name)

    @field_validator("dataset_version")
    @classmethod
    def _validate_dataset_version(cls, value: str) -> str:
        return validate_analytics_identifier(value, "dataset_version", nullable=False)  # type: ignore[return-value]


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


class ModelRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    chat_id: UUID | None
    raven_owner_user_id: str | None = None
    raven_site: str | None = None
    raven_channel_id: str | None = None
    raven_triggering_message_id: str | None = None
    raven_answer_message_id: str | None = None
    invocation_kind: str
    outcome: str
    started_at: datetime
    completed_at: datetime | None
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_tokens: int | None
    usage_source: str | None

    @field_validator("started_at", "completed_at", mode="before")
    @classmethod
    def _normalize_times(cls, value: datetime | None) -> datetime | None:
        return None if value is None else normalize_utc(value)
