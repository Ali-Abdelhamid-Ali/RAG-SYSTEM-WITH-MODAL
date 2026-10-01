"""Mirrors strict legacy-compatible message transport validation."""
from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.DB.schemas.messages import MessageCreate


def _payload() -> dict[str, object]:
    return {
        "message_id": uuid4(),
        "chat_id": uuid4(),
        "role": "assistant",
        "content": "Synthetic reply",
        "token_count": None,
        "response_time_ms": None,
        "model_used": "medmo-8b",
        "error_flag": False,
    }


def test_message_create_preserves_unknown_usage_as_null_and_rejects_invalid_role_or_counts() -> None:
    message = MessageCreate(**_payload())
    assert (message.token_count, message.response_time_ms, message.model_used) == (None, None, "medmo-8b")

    with pytest.raises(ValidationError, match="role"):
        MessageCreate(**{**_payload(), "role": "bot"})
    with pytest.raises(ValidationError, match="non-negative"):
        MessageCreate(**{**_payload(), "token_count": -1})
    with pytest.raises(ValidationError, match="boolean"):
        MessageCreate(**{**_payload(), "error_flag": "false"})
    with pytest.raises(ValidationError, match="extra_forbidden"):
        MessageCreate(**{**_payload(), "raw_provider_response": "not persisted"})
