"""Mirrors `scr/DB/models/chat_event.py` structural contract."""
from scr.DB.models.chat_event import ChatEvent


def test_chat_event_columns_support_server_received_focus_evidence() -> None:
    assert {"id", "ui_session_id", "event_type", "bucket_started_at", "received_at", "raven_provenance_key"} <= set(ChatEvent.__table__.c.keys())
