"""Strict, server-derived Raven provenance contracts.

These schemas are deliberately not browser request models.  The bridge creates
them only after it has verified the native Raven owner, channel and message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from ..models.base import normalize_utc


MAX_RAVEN_IDENTIFIER_CHARS = 255


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _native_identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(char) < 32 for char in value) or len(value) > MAX_RAVEN_IDENTIFIER_CHARS:
        raise ValueError(f"{field} must be non-empty UTF-8 text no longer than {MAX_RAVEN_IDENTIFIER_CHARS} characters")
    return value


class RavenConversationRef(_StrictModel):
    """The exact native Raven conversation identity, never a UUID projection."""

    owner_user_id: str
    site: str
    channel_id: str

    @field_validator("owner_user_id")
    @classmethod
    def _owner(cls, value: str) -> str:
        # tabUser.name is constrained by the existing ERP FK contract.
        value = _native_identifier(value, "owner_user_id")
        if len(value) > 140:
            raise ValueError("owner_user_id must be no longer than 140 characters")
        return value

    @field_validator("site", "channel_id")
    @classmethod
    def _identifier(cls, value: str, info) -> str:
        return _native_identifier(value, info.field_name)


class RavenMessageRef(RavenConversationRef):
    message_id: str

    @field_validator("message_id")
    @classmethod
    def _message(cls, value: str) -> str:
        return _native_identifier(value, "message_id")

