"""Shared wire contracts for the non-RAG chat API surface.

Transport adapters resolve an authenticated Raven bridge before they construct
these payloads.  These models deliberately contain no browser-supplied owner
identity.

Every identity ``source`` is ``"native"``.  The ``"legacy"`` value named a row
of the ``chats``/``messages`` projection, which is dropped at the Alembic head
(``20261002_retire_legacy_chat_projection``, which also refused to run while
any retained legacy UUID reference was set).  It was removed from these
contracts on 2026-10-06.  The always-null legacy UUID fields of the response
models (``chat_id``, ``message_id``, ``source_chat_id``, ``source_message_id``)
and ``question_scope.legacy_projection_count`` (always 0) are kept so the
response shapes do not change.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# The transport contract must never be more permissive than the repository
# that finally stores the value, otherwise an input the API accepts raises in
# persistence instead of returning a validation error.  These limits are
# therefore imported, never restated.
from scr.DB.validation import (
    MAX_ANALYTICS_DETAIL_BYTES,
    MAX_DATABASE_INTEGER,
    MAX_RAVEN_IDENTIFIER_LENGTH,
    MAX_CHAT_TITLE_LENGTH,
    MAX_FEEDBACK_REASON_CODE_LENGTH,
    MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES,
    ChatEventType,
    MemoryFactKind,
    MessageFeedbackValue,
    validate_analytics_detail,
    validate_chat_title,
    validate_feedback_reason_code,
    validate_feedback_suggested_answer,
)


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
    event_type: ChatEventType


class MemoryFactCreatePayload(BaseModel):
    """Approve a resolver-proven user message without browser-owned content."""

    model_config = ConfigDict(extra="forbid")

    # Required, so an omitted source stays the 422 it always was.  A projected
    # ``source_message_id`` is no longer a field: ``extra="forbid"`` refuses it.
    source: Literal["native"]
    native_source_message_id: str | None = Field(default=None, min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    kind: MemoryFactKind = "preference"
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def future_expiry(cls, value: datetime | None) -> datetime | None:
        return _future_expiry(value)

    @model_validator(mode="after")
    def exactly_one_source(self) -> "MemoryFactCreatePayload":
        if self.native_source_message_id is not None:
            return self
        raise ValueError("memory approval requires a native source locator")


class NativeMemoryFactSourceResponse(BaseModel):
    site: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    conversation_channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)


class MemoryFactResponse(BaseModel):
    source: Literal["native"]
    fact_id: UUID
    source_chat_id: UUID | None = None
    source_message_id: UUID | None = None
    native_source: NativeMemoryFactSourceResponse | None = None
    kind: MemoryFactKind
    content: str
    approved_at: str
    last_used_at: str | None = None
    expires_at: str | None = None

    @model_validator(mode="after")
    def exact_source_lineage(self) -> "MemoryFactResponse":
        if self.source_chat_id is None and self.source_message_id is None and self.native_source is not None:
            return self
        raise ValueError("memory fact must expose exactly its native source lineage")


class MemoryFactListResponse(BaseModel):
    facts: list[MemoryFactResponse]


class MemoryFactDeletedResponse(BaseModel):
    status: Literal["deleted"]


class MessageFeedbackPayload(BaseModel):
    native_source_revision: int | None = Field(default=None, strict=True, ge=1, le=MAX_DATABASE_INTEGER)
    model_config = ConfigDict(extra="forbid")

    feedback: MessageFeedbackValue | None = None
    reason_code: str | None = Field(default=None, min_length=1, max_length=MAX_FEEDBACK_REASON_CODE_LENGTH)
    # ``detail`` and ``suggested_answer`` are byte-bounded in the repository
    # because they protect byte-sized TEXT columns.  A character bound here
    # would accept roughly twice as much Arabic as persistence allows.
    detail: str | None = Field(default=None, max_length=MAX_ANALYTICS_DETAIL_BYTES)
    suggested_answer: str | None = Field(
        default=None, min_length=1, max_length=MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES
    )

    @field_validator("reason_code")
    @classmethod
    def repository_bounded_reason_code(cls, value: str | None) -> str | None:
        return validate_feedback_reason_code(value)

    @field_validator("detail")
    @classmethod
    def repository_bounded_detail(cls, value: str | None) -> str | None:
        return validate_analytics_detail(value)

    @field_validator("suggested_answer")
    @classmethod
    def repository_bounded_suggested_answer(cls, value: str | None) -> str | None:
        return validate_feedback_suggested_answer(value)


class AnalyticsReceipt(BaseModel):
    """Receipt of an event or feedback write.

    The administrator analytics/training contracts that used to follow were
    removed with their routes and tables in M8.2 (2026-10-12).
    """

    status: Literal["recorded", "deduplicated", "updated"]


class NativeConversationReferenceResponse(BaseModel):
    """Native Raven identity; no deterministic UUID is invented for it."""

    model_config = ConfigDict(extra="forbid")

    site: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    conversation_channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)


class NativeMessageReferenceResponse(NativeConversationReferenceResponse):
    message_channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)


class ChatHeaderResponse(BaseModel):
    """Header identity and optional authoritative native conversation timing."""

    source: Literal["native"]
    chat_id: UUID | None = None
    native_conversation: NativeConversationReferenceResponse | None = None
    title: str | None = None
    title_source: str | None = None
    created_at: str | None = None
    last_activity_at: str | None = None
    last_activity_is_creation_fallback: bool | None = None

    @model_validator(mode="after")
    def validate_identity_source(self) -> "ChatHeaderResponse":
        if self.chat_id is None and self.native_conversation is not None:
            if self.created_at is None or self.last_activity_at is None or self.last_activity_is_creation_fallback is None:
                raise ValueError("native header requires verified conversation timestamps")
            return self
        raise ValueError("header must contain exactly the native identity source")


class ChatMessageResponse(BaseModel):
    source: Literal["native"]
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
        if self.message_id is None and self.native_message is not None:
            return self
        raise ValueError("message must contain exactly the native identity source")


class ChatMessagePageResponse(BaseModel):
    messages: list[ChatMessageResponse]
    next_cursor: str | None = None
    has_more: bool


class ChatTitlePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_CHAT_TITLE_LENGTH)

    @field_validator("title")
    @classmethod
    def repository_bounded_title(cls, value: str) -> str:
        """Normalize exactly as the repository does, before it is stored."""

        return validate_chat_title(value)


class NativeSourceFeedbackReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid',strict=True)
    status: Literal['updated']
    native_source_revision: int = Field(ge=1,le=MAX_DATABASE_INTEGER)
    current_revision: int = Field(ge=1,le=MAX_DATABASE_INTEGER)
    native_source_status: Literal['applied','duplicate','stale']
