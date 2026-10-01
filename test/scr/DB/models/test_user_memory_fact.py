"""Mirrors native fact/state shape in ``scr/DB/models/user_memory_fact.py``."""
from __future__ import annotations

from scr.DB.models.user_memory_fact import UserMemoryFact


def test_fact_model_contains_separate_approval_and_conversation_state_columns() -> None:
    fields = set(UserMemoryFact.__table__.c.keys())
    assert {
        "record_type", "approved_at", "expires_at", "display_title", "title_source",
        "summary", "summary_version", "summary_watermark_message_id", "raven_provenance_key",
    } <= fields
    checks = {constraint.name for constraint in UserMemoryFact.__table__.constraints}
    assert "ck_user_memory_facts_exactly_one_owner" in checks
