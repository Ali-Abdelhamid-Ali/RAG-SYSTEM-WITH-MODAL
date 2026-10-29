"""Bounded wire contracts for the Raven service-to-service stream."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from scr.shared.service_auth import declared_service_auth_mode
from scr.DB.validation import (
    MAX_ACCESS_USER_ID_LENGTH,
    MAX_DATABASE_INTEGER,
    MAX_RAVEN_IDENTIFIER_LENGTH,
    VALID_ANSWER_FALLBACK_STATUSES,
    VALID_ANSWER_FINISH_REASONS,
    VALID_ANSWER_OUTCOMES,
    AnswerFallbackStatus,
    AnswerFinishReason,
    AnswerOutcome,
)


STREAM_VERSION = 1
# Text may contain line breaks, which JSON escapes as two bytes.  This limit
# leaves room for the complete public event envelope without truncating an
# otherwise valid 60 KiB assistant answer during reconnect recovery.
MAX_STREAM_TEXT_BYTES = 60_000
MIN_STREAM_FRAME_BYTES = 131_072
EVENT_TYPES = frozenset({"snapshot", "gap", "started", "delta", "generation_finished", "committed", "failed", "uncertain"})
# Declared once in ``scr/DB/validation.py`` (P4); these names are kept for the
# validators below.
_ANSWER_OUTCOMES = VALID_ANSWER_OUTCOMES
_FINISH_REASONS = VALID_ANSWER_FINISH_REASONS
_FALLBACK_STATUSES = VALID_ANSWER_FALLBACK_STATUSES


class RavenStreamEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = STREAM_VERSION
    type: str
    seq: int = Field(ge=0)
    epoch: str = Field(default="", max_length=64)
    job_id: UUID
    site: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    owner_user_id: str = Field(min_length=1, max_length=MAX_ACCESS_USER_ID_LENGTH)
    channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    source_revision: StrictInt = Field(default=0, ge=0, le=MAX_DATABASE_INTEGER)
    question_digest: str = Field(min_length=64, max_length=64)
    reply_message_id: UUID | None = None
    # A snapshot is a transport recovery hint only.  The durable job endpoint
    # remains the authority for its state.
    state: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, max_length=MAX_STREAM_TEXT_BYTES)
    # Terminal answer metadata is a tiny server-derived projection of the
    # durable answer-decision snapshot.  It never carries a prompt, source,
    # score, URL, or opaque durable identifier.
    answer_outcome: AnswerOutcome | None = None
    finish_reason: AnswerFinishReason | None = None
    fallback_status: AnswerFallbackStatus | None = None
    # Service-derived only. A visual observation is valid exclusively for the
    # verified-image, no-textual-source completion branch.
    observation_kind: Literal["visual_observation"] | None = None

    @field_validator("type")
    @classmethod
    def known_type(cls, value: str) -> str:
        if value not in EVENT_TYPES:
            raise ValueError("unknown stream event type")
        return value

    @field_validator("text")
    @classmethod
    def bounded_text_bytes(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode("utf-8")) > MAX_STREAM_TEXT_BYTES:
            raise ValueError("stream text exceeds byte limit")
        return value

    @model_validator(mode="after")
    def terminal_answer_metadata_is_complete_and_applicable(self) -> "RavenStreamEvent":
        values = (self.answer_outcome, self.finish_reason, self.fallback_status)
        if self.observation_kind is not None and (
            self.type not in {"generation_finished", "snapshot"}
            or self.answer_outcome != "model"
            or self.finish_reason not in _FINISH_REASONS
            or self.fallback_status in {"no_context", "clarification"}
        ):
            raise ValueError("visual observation terminal metadata is invalid")
        if all(value is None for value in values):
            return self
        if self.type not in {"generation_finished", "snapshot"}:
            raise ValueError("terminal answer metadata is only valid on a terminal preview")
        if self.answer_outcome not in _ANSWER_OUTCOMES or self.fallback_status not in _FALLBACK_STATUSES:
            raise ValueError("terminal answer metadata is invalid")
        if self.answer_outcome in {"no_context", "clarification"}:
            if self.finish_reason is not None or self.fallback_status != self.answer_outcome:
                raise ValueError("no-context terminal metadata is invalid")
            return self
        if self.answer_outcome == "outside_sources":
            # M5.3: a completed model answer that displays no citation.  It may
            # be the general-knowledge answer to a no-context question, so
            # ``no_context`` is its one extra fallback; never ``clarification``
            # and never a visual observation (refused above).
            if self.finish_reason not in _FINISH_REASONS or self.fallback_status == "clarification":
                raise ValueError("outside-sources terminal metadata is invalid")
            return self
        if self.finish_reason not in _FINISH_REASONS or self.fallback_status in {"no_context", "clarification"}:
            raise ValueError("model terminal metadata is invalid")
        return self


@dataclass(frozen=True)
class RavenStreamSettings:
    enabled: bool
    redis_url: str = field(repr=False)
    service_token: str = field(repr=False)
    site: str
    max_subscriptions: int = 32
    max_frame_bytes: int = MIN_STREAM_FRAME_BYTES
    stream_maxlen: int = 256
    snapshot_ttl_seconds: int = 3_600

    @classmethod
    def from_environment(cls) -> "RavenStreamSettings":
        enabled = os.getenv("RAVEN_STREAM_ENABLED", "false").strip().lower() == "true"
        value = cls(
            enabled=enabled,
            redis_url=os.getenv("RAVEN_STREAM_REDIS_URL", "").strip(),
            service_token=os.getenv("RAVEN_STREAM_SERVICE_TOKEN", "").strip(),
            site=os.getenv("RAVEN_STREAM_SITE", "").strip(),
        )
        if enabled:
            value.validate()
        return value

    def validate(self) -> None:
        if not self.redis_url.startswith(("redis://", "rediss://")):
            raise ValueError("RAVEN_STREAM_REDIS_URL must be a Redis URL when streaming is enabled")
        # Signed deployments authenticate the relay through the dedicated
        # service-auth keyring.  The legacy bearer remains required unless the
        # deployment *explicitly declared* signed mode: an absent
        # ``RAVEN_SERVICE_AUTH_MODE`` still requires it.  The variable and its
        # default are declared once in ``scr.shared.service_auth``; this check
        # deliberately reads the declared value, not the default (WS5: using
        # the ``signed`` default here would stop requiring the bearer for an
        # unset mode, a behaviour change).
        if declared_service_auth_mode() != "signed" and (len(self.service_token) < 32 or not self.service_token.isascii()):
            raise ValueError("RAVEN_STREAM_SERVICE_TOKEN must be an ASCII secret of at least 32 characters")
        if not self.site or len(self.site) > 255:
            raise ValueError("RAVEN_STREAM_SITE is required when streaming is enabled")
        if not isinstance(self.max_frame_bytes, int) or self.max_frame_bytes < MIN_STREAM_FRAME_BYTES:
            raise ValueError(f"RAVEN stream frame limit must be at least {MIN_STREAM_FRAME_BYTES} bytes")
        if not isinstance(self.stream_maxlen, int) or self.stream_maxlen < 1:
            raise ValueError("RAVEN stream max length must be positive")
        if not isinstance(self.snapshot_ttl_seconds, int) or self.snapshot_ttl_seconds < 1:
            raise ValueError("RAVEN stream snapshot TTL must be positive")
