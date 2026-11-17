from __future__ import annotations

from pathlib import Path

import pytest

from scr.DB.config import DatabaseConfigurationError, DatabaseSettings
from scr.DB.alembic_ownership import CHECKPOINT_OWNED_TABLES, RETIREMENT_OWNED_TABLES
from scr.DB.migration import ACTIVE_OWNED_TABLES, BROWSER_AUTH_OWNED_TABLES, HISTORICAL_OWNED_TABLES, LIBRARY_OWNED_TABLES, owned_table_name


ROOT = Path(__file__).resolve().parents[3]


def test_active_database_scope_has_only_retained_native_tables() -> None:
    assert ACTIVE_OWNED_TABLES == {
        "rag_chat_jobs",
        "user_memory_facts",
        "message_feedback",
        "retrieval_results",
        *LIBRARY_OWNED_TABLES, *BROWSER_AUTH_OWNED_TABLES,
        "rag_student_feedback_events", "rag_student_feedback_gate",
        "rag_raven_inbox_cursors", "rag_mobile_assistant_turns",
        *CHECKPOINT_OWNED_TABLES, *RETIREMENT_OWNED_TABLES,
    }
    assert {"chats", "messages"} <= HISTORICAL_OWNED_TABLES
    assert {"chats", "messages"}.isdisjoint(ACTIVE_OWNED_TABLES)


def test_migrations_reject_non_rag_table_names() -> None:
    with pytest.raises(RuntimeError, match="do not own table"):
        owned_table_name("tabUser")


def test_database_configuration_requires_mariadb_and_has_no_sensitive_echo() -> None:
    with pytest.raises(DatabaseConfigurationError, match=r"mysql\+pymysql"):
        DatabaseSettings("postgresql://student:secret@example.invalid/chat")
    with pytest.raises(DatabaseConfigurationError) as failure:
        DatabaseSettings("mysql+pymysql://student:secret@example.invalid")
    assert "secret" not in str(failure.value)


def test_native_readiness_contract_mentions_source_revision_correlation_and_current_head() -> None:
    source = (ROOT / "scr/integrations/raven_persistence.py").read_text(encoding="utf-8")
    assert '"source_revision"' in source
    assert '"request_id", "trace_id", "traceparent"' in source
    # The worker persists terminal decision metadata for every native answer,
    # so readiness fails closed until that project-owned column is available.
    assert '"answer_decision_json"' in source
    assert '_REQUIRED_NATIVE_SCHEMA_REVISION = "20261115_retire_completion"' in source
    assert '"rag_library_pages_json", "rag_library_source_spans_json", "cited"' in source


def test_source_revision_migration_follows_native_refs() -> None:
    source = (ROOT / "alembic/versions/20261001_raven_source_revision.py").read_text(encoding="utf-8")
    assert 'down_revision = "20260930_raven_native_refs"' in source
    assert '"source_revision"' in source
    assert '"raven_source_revision"' in source
