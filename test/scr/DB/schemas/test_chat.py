"""Mirrors chat transport identity validation without creating retired tables."""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.DB.schemas.chat import ChatCreate, ChatRead


def test_chat_create_requires_a_real_uuid_and_forbids_browser_extra_fields() -> None:
    chat_id = uuid4()
    assert ChatCreate(chat_id=chat_id).chat_id == chat_id
    with pytest.raises(ValidationError):
        ChatCreate(chat_id=str(chat_id))
    with pytest.raises(ValidationError, match="extra_forbidden"):
        ChatCreate(chat_id=chat_id, owner_user_id="browser-claimed")


def test_chat_read_normalizes_timestamps_and_requires_the_full_persisted_snapshot() -> None:
    read = ChatRead(
        id=uuid4(),
        title="Synthetic conversation",
        created_at=datetime(2026, 9, 30, 10, 0, 0),
        last_message_at=datetime(2026, 9, 30, 10, 1, 0, tzinfo=UTC),
        summary=None,
        summary_token_count=None,
        summary_through_message_id=None,
        summary_version=0,
        summary_updated_at=None,
        total_tokens_used=0,
    )
    assert read.created_at.tzinfo is UTC
    missing = read.model_dump()
    missing.pop("summary_version")
    with pytest.raises(ValidationError, match="summary_version"):
        ChatRead(**missing)
