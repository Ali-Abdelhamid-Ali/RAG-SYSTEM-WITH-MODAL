"""Mirrors strict native analytics payload validation."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.DB.schemas.native_analytics import NativeChatEventCreate, NativeMessageFeedbackUpsert, NativeTrainingDraftCreate
from uuid import uuid4


def test_native_event_accepts_only_bounded_ui_event_kinds() -> None:
    event = NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="focus")
    assert event.event_type == "focus"
    with pytest.raises(ValidationError):
        NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="heartbeat")


def test_native_feedback_rejects_an_unbounded_reason_code() -> None:
    with pytest.raises(ValidationError):
        NativeMessageFeedbackUpsert(feedback="like", reason_code="x" * 65)


def test_native_training_draft_requires_a_uuid_run_identifier_and_nonempty_dataset_version() -> None:
    payload = NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4())
    assert payload.use_suggested_answer is False
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="", model_run_id=uuid4())
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id="not-a-uuid")
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4(), unexpected="value")
