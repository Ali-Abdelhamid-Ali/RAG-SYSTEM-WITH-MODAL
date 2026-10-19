"""Mirrors legacy message projection shape for migration-only coverage."""
from scr.DB.models.messages import Message


def test_legacy_message_projection_keeps_nullable_token_count() -> None:
    assert Message.__table__.c.token_count.nullable is True
    assert {"role", "content", "response_time_ms", "error_flag"} <= set(Message.__table__.c.keys())
