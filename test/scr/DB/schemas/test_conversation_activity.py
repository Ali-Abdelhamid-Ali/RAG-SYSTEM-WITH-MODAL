"""Mirrors strict native conversation activity payload validation.

``schemas/conversation_activity.py`` (``conversation``) holds these contracts
since 2026-10-11; the tests moved here unchanged from ``test_native_analytics.py``.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.DB.schemas.conversation_activity import NativeChatEventCreate, NativeMessageFeedbackUpsert


def test_native_event_accepts_only_bounded_ui_event_kinds() -> None:
    event = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="focus")
    assert event.event_type == "focus"
    with pytest.raises(ValidationError):
        NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="heartbeat")


def test_native_feedback_rejects_an_unbounded_reason_code() -> None:
    with pytest.raises(ValidationError):
        NativeMessageFeedbackUpsert(feedback="like", reason_code="x" * 65)
