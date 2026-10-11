"""Strict, server-derived Raven provenance contracts.

These schemas are deliberately not browser request models.  The bridge creates
them only after it has verified the native Raven owner, channel and message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from scr.DB.validation import MAX_RAVEN_IDENTIFIER_LENGTH, validate_raven_identifier

from ..models.base import normalize_utc


MAX_RAVEN_IDENTIFIER_CHARS = MAX_RAVEN_IDENTIFIER_LENGTH


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _native_identifier(value: str, field: str) -> str:
    # The rule lives in ``scr.DB.validation`` so the transport contracts can
    # import the same one instead of restating a weaker summary of it.
    return validate_raven_identifier(value, field)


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

