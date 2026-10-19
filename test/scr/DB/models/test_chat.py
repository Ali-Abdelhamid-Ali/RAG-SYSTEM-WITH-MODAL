"""Mirrors legacy projection shape for migration-only coverage."""
from scr.DB.models.chat import Chat


def test_legacy_chat_projection_remains_migration_compatible() -> None:
    assert {"id", "title", "title_source", "summary", "summary_version", "total_tokens_used"} <= set(Chat.__table__.c.keys())
