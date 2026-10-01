"""Mirrors active ownership filtering in `scr/DB/migration.py`."""
from __future__ import annotations

import pytest

from scr.DB.migration import ACTIVE_OWNED_TABLES, HISTORICAL_OWNED_TABLES, owned_table_name


def test_active_database_scope_has_only_retained_native_tables() -> None:
    assert ACTIVE_OWNED_TABLES == {"rag_chat_jobs", "user_memory_facts", "model_runs", "chat_events", "message_feedback", "retrieval_results", "training_examples"}
    assert {"chats", "messages"} <= HISTORICAL_OWNED_TABLES
    assert {"chats", "messages"}.isdisjoint(ACTIVE_OWNED_TABLES)


def test_owned_table_name_rejects_erp_tables() -> None:
    with pytest.raises(RuntimeError, match="do not own table"):
        owned_table_name("tabUser")
