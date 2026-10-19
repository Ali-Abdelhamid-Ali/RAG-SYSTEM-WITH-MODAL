"""Mirrors `scr/DB/models/message_feedback.py` structural contract."""
from scr.DB.models.message_feedback import MessageFeedback


def test_message_feedback_columns_support_corrective_review() -> None:
    assert {"feedback", "reason_code", "detail", "suggested_answer", "raven_message_id"} <= set(MessageFeedback.__table__.c.keys())
