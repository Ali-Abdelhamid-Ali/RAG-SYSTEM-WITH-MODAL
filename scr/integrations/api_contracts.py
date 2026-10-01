"""Shared wire contracts for the non-RAG chat API surface.

Transport adapters resolve either a loopback cookie session or an authenticated
Raven bridge before they construct these payloads.  These models deliberately
contain no browser-supplied owner identity.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _future_expiry(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("expires_at must include an offset")
    normalized = value.astimezone(UTC)
    if normalized <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return normalized


class ApiErrorResponse(BaseModel):
    """Documentation-compatible envelope for domain and validation errors."""

    error: str | None = None
    detail: str | list[Any]
    request_id: str | None = None


class ChatEventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ui_session_id: UUID
    event_id: UUID
    event_type: Literal["open", "focus", "blur", "close"]


class MemoryFactCreatePayload(BaseModel):
    """Approve a resolver-proven user message without browser-owned content."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["legacy", "native"] = "legacy"
    source_message_id: UUID | None = None
    native_source_message_id: str | None = Field(default=None, min_length=1, max_length=255)
    kind: Literal["preference", "profile"] = "preference"
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def future_expiry(cls, value: datetime | None) -> datetime | None:
        return _future_expiry(value)

    @model_validator(mode="after")
    def exactly_one_source(self) -> "MemoryFactCreatePayload":
        if self.source == "legacy" and self.source_message_id is not None and self.native_source_message_id is None:
            return self
        if self.source == "native" and self.source_message_id is None and self.native_source_message_id is not None:
            return self
        raise ValueError("memory approval requires exactly one source locator for its declared source")


class MemoryFactExpiryPatch(BaseModel):
    """Set a future expiry, or explicitly clear it with JSON null."""

    model_config = ConfigDict(extra="forbid")

    expires_at: datetime | None

    @field_validator("expires_at")
    @classmethod
    def future_or_clear_expiry(cls, value: datetime | None) -> datetime | None:
        return _future_expiry(value)


class NativeMemoryFactSourceResponse(BaseModel):
    site: str = Field(min_length=1, max_length=255)
    conversation_channel_id: str = Field(min_length=1, max_length=255)
    message_id: str = Field(min_length=1, max_length=255)


class MemoryFactResponse(BaseModel):
    source: Literal["legacy", "native"] = "legacy"
    fact_id: UUID
    source_chat_id: UUID | None = None
    source_message_id: UUID | None = None
    native_source: NativeMemoryFactSourceResponse | None = None
    kind: Literal["preference", "profile"]
    content: str
    approved_at: str
    last_used_at: str | None = None
    expires_at: str | None = None

    @model_validator(mode="after")
    def exact_source_lineage(self) -> "MemoryFactResponse":
        if self.source == "legacy" and self.source_chat_id is not None and self.source_message_id is not None and self.native_source is None:
            return self
        if self.source == "native" and self.source_chat_id is None and self.source_message_id is None and self.native_source is not None:
            return self
        raise ValueError("memory fact must expose exactly one stored source lineage")


class MemoryFactListResponse(BaseModel):
    facts: list[MemoryFactResponse]


class MemoryFactDeletedResponse(BaseModel):
    status: Literal["deleted"]


class MessageFeedbackPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback: Literal["like", "dislike"] | None = None
    reason_code: str | None = Field(default=None, min_length=1, max_length=64)
    detail: str | None = Field(default=None, max_length=2_048)
    suggested_answer: str | None = Field(default=None, min_length=1, max_length=12_000)


class AnalyticsReceipt(BaseModel):
    status: Literal["recorded", "deduplicated", "updated"]


class AnalyticsWindowResponse(BaseModel):
    start_at: str
    end_at: str


class AnalyticsChatEventsResponse(BaseModel):
    count: int
    open_count: int
    observed_unique_sessions: int
    observed_focus_seconds: int
    focus_pair_count: int
    focus_unmatched_count: int


class AnalyticsRunOutcomesResponse(BaseModel):
    succeeded: int
    failed: int
    uncertain: int
    started: int
    cancelled: int


class AnalyticsUsageResponse(BaseModel):
    known_run_count: int
    unknown_run_count: int
    input_tokens: int | None = None
    input_unknown_count: int
    output_tokens: int | None = None
    output_unknown_count: int
    total_tokens: int | None = None
    total_unknown_count: int


class AnalyticsModelRunsResponse(BaseModel):
    count: int
    outcomes: AnalyticsRunOutcomesResponse
    usage: AnalyticsUsageResponse


class AnalyticsQuestionScopeResponse(BaseModel):
    """Question provenance without replacing the established total field."""

    legacy_projection_count: int
    native_accepted_count: int
    native_basis: Literal["accepted_native_answer_jobs"]


class AnalyticsLatencyResponse(BaseModel):
    sample_count: int
    average: float | None = None
    scope: Literal["gateway_call_only"]


class AnalyticsPeakHourResponse(BaseModel):
    timezone: Literal["Africa/Khartoum"]
    hour_start: str
    event_count: int
    observed_unique_sessions: int


class NativeConversationReferenceResponse(BaseModel):
    """Native Raven identity; no deterministic UUID is invented for it."""

    model_config = ConfigDict(extra="forbid")

    site: str = Field(min_length=1, max_length=255)
    conversation_channel_id: str = Field(min_length=1, max_length=255)


class NativeMessageReferenceResponse(NativeConversationReferenceResponse):
    message_channel_id: str = Field(min_length=1, max_length=255)
    message_id: str = Field(min_length=1, max_length=255)


class AnalyticsChatMetricsResponse(BaseModel):
    """Per-conversation metrics retain the actual identity source explicitly."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["legacy", "native"]
    chat_id: UUID | None = None
    native_conversation: NativeConversationReferenceResponse | None = None
    event_count: int
    open_count: int
    observed_unique_sessions: int
    question_count: int
    model_run_count: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None

    @model_validator(mode="after")
    def validate_identity_source(self) -> "AnalyticsChatMetricsResponse":
        if self.source == "legacy" and self.chat_id is not None and self.native_conversation is None:
            return self
        if self.source == "native" and self.chat_id is None and self.native_conversation is not None:
            return self
        raise ValueError("metrics must contain exactly one identity source")


class AnalyticsSummaryResponse(BaseModel):
    window: AnalyticsWindowResponse
    chat_events: AnalyticsChatEventsResponse
    questions: int
    question_scope: AnalyticsQuestionScopeResponse
    model_runs: AnalyticsModelRunsResponse
    latency_ms: AnalyticsLatencyResponse
    peak_hours: list[AnalyticsPeakHourResponse]
    chats: list[AnalyticsChatMetricsResponse]

    @model_validator(mode="after")
    def validate_question_provenance_total(self) -> "AnalyticsSummaryResponse":
        if self.questions != (
            self.question_scope.legacy_projection_count + self.question_scope.native_accepted_count
        ):
            raise ValueError("questions must equal the explicit legacy and native counts")
        return self


class TrainingMutationResponse(BaseModel):
    example_id: UUID
    review_state: Literal["pending", "approved", "rejected"]
    eligible: bool
    review_version: int


class TrainingNativeLineageResponse(NativeConversationReferenceResponse):
    """Stored native source references for privileged training review only."""

    question_message_id: str = Field(min_length=1, max_length=255)
    answer_message_id: str = Field(min_length=1, max_length=255)


class _TrainingLineageResponse(BaseModel):
    source: Literal["legacy", "native"] = "legacy"
    native_lineage: TrainingNativeLineageResponse | None = None

    @model_validator(mode="after")
    def validate_lineage(self):
        if self.source == "legacy" and self.native_lineage is None:
            return self
        if self.source == "native" and self.native_lineage is not None:
            return self
        raise ValueError("training item must expose exactly one stored lineage source")


class TrainingReviewItemResponse(_TrainingLineageResponse):
    example_id: UUID
    dataset_version: str
    prompt: str
    completion: str
    review_state: Literal["pending", "approved", "rejected"]
    eligible: bool
    review_version: int
    source_feedback_id: UUID | None = None


class TrainingExportItemResponse(_TrainingLineageResponse):
    example_id: UUID
    dataset_version: str
    prompt: str
    completion: str
    source_feedback_id: UUID | None = None
    model_run_id: UUID | None = None


class TrainingReviewPageResponse(BaseModel):
    examples: list[TrainingReviewItemResponse]
    next_cursor: str | None = None
    has_more: bool


class TrainingExportPageResponse(BaseModel):
    examples: list[TrainingExportItemResponse]
    next_cursor: str | None = None
    has_more: bool


class ChatHeaderResponse(BaseModel):
    """Header identity and optional authoritative native conversation timing."""

    source: Literal["legacy", "native"]
    chat_id: UUID | None = None
    native_conversation: NativeConversationReferenceResponse | None = None
    title: str | None = None
    title_source: str | None = None
    created_at: str | None = None
    last_activity_at: str | None = None
    last_activity_is_creation_fallback: bool | None = None

    @model_validator(mode="after")
    def validate_identity_source(self) -> "ChatHeaderResponse":
        if self.source == "legacy" and self.chat_id is not None and self.native_conversation is None:
            if any(value is not None for value in (self.created_at, self.last_activity_at, self.last_activity_is_creation_fallback)):
                raise ValueError("legacy header cannot carry native conversation timestamps")
            return self
        if self.source == "native" and self.chat_id is None and self.native_conversation is not None:
            if self.created_at is None or self.last_activity_at is None or self.last_activity_is_creation_fallback is None:
                raise ValueError("native header requires verified conversation timestamps")
            return self
        raise ValueError("header must contain exactly one identity source")


class ChatMessageResponse(BaseModel):
    source: Literal["legacy", "native"]
    message_id: UUID | None = None
    native_message: NativeMessageReferenceResponse | None = None
    role: Literal["user", "assistant"]
    content: str
    timestamp: str
    model_used: str | None = None
    response_time_ms: int | None = None
    feedback: str | None = None

    @model_validator(mode="after")
    def validate_identity_source(self) -> "ChatMessageResponse":
        if self.source == "legacy" and self.message_id is not None and self.native_message is None:
            return self
        if self.source == "native" and self.message_id is None and self.native_message is not None:
            return self
        raise ValueError("message must contain exactly one identity source")


class ChatMessagePageResponse(BaseModel):
    messages: list[ChatMessageResponse]
    next_cursor: str | None = None
    has_more: bool


class ChatTitlePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=255)
