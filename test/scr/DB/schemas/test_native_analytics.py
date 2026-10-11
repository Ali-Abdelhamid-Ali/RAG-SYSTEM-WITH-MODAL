"""Mirrors strict native analytics (training draft) payload validation.

The event and feedback contract tests moved to ``test_conversation_activity.py``
on 2026-10-11.
"""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate


def test_native_training_draft_requires_a_uuid_run_identifier_and_nonempty_dataset_version() -> None:
    payload = NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4())
    assert payload.use_suggested_answer is False
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="", model_run_id=uuid4())
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id="not-a-uuid")
    with pytest.raises(ValidationError):
        NativeTrainingDraftCreate(dataset_version="synthetic-v1", model_run_id=uuid4(), unexpected="value")
