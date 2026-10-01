"""Bounded wire contracts for the Raven service-to-service stream."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator


STREAM_VERSION = 1
# Text may contain line breaks, which JSON escapes as two bytes.  This limit
# leaves room for the complete public event envelope without truncating an
# otherwise valid 60 KiB assistant answer during reconnect recovery.
MAX_STREAM_TEXT_BYTES = 60_000
MIN_STREAM_FRAME_BYTES = 131_072
EVENT_TYPES = frozenset({"snapshot", "gap", "started", "delta", "generation_finished", "committed", "failed", "uncertain"})


class RavenStreamEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = STREAM_VERSION
    type: str
    seq: int = Field(ge=0)
    epoch: str = Field(default="", max_length=64)
    job_id: UUID
    site: str = Field(min_length=1, max_length=255)
    owner_user_id: str = Field(min_length=1, max_length=140)
    channel_id: str = Field(min_length=1, max_length=255)
    question_message_id: str = Field(min_length=1, max_length=255)
    source_revision: StrictInt = Field(default=0, ge=0, le=2_147_483_647)
    question_digest: str = Field(min_length=64, max_length=64)
    reply_message_id: UUID | None = None
    # A snapshot is a transport recovery hint only.  The durable job endpoint
    # remains the authority for its state.
    state: str | None = Field(default=None, max_length=32)
    text: str | None = Field(default=None, max_length=MAX_STREAM_TEXT_BYTES)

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
        # service-auth keyring.  The legacy bearer remains required only for
        # explicitly configured development compatibility.
        auth_mode = os.getenv("RAVEN_SERVICE_AUTH_MODE", "legacy").strip().lower()
        if auth_mode != "signed" and (len(self.service_token) < 32 or not self.service_token.isascii()):
            raise ValueError("RAVEN_STREAM_SERVICE_TOKEN must be an ASCII secret of at least 32 characters")
        if not self.site or len(self.site) > 255:
            raise ValueError("RAVEN_STREAM_SITE is required when streaming is enabled")
        if not isinstance(self.max_frame_bytes, int) or self.max_frame_bytes < MIN_STREAM_FRAME_BYTES:
            raise ValueError(f"RAVEN stream frame limit must be at least {MIN_STREAM_FRAME_BYTES} bytes")
        if not isinstance(self.stream_maxlen, int) or self.stream_maxlen < 1:
            raise ValueError("RAVEN stream max length must be positive")
        if not isinstance(self.snapshot_ttl_seconds, int) or self.snapshot_ttl_seconds < 1:
            raise ValueError("RAVEN stream snapshot TTL must be positive")
