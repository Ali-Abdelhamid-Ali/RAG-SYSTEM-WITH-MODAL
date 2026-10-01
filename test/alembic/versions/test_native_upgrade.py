"""Current-head upgrade and retirement assertions for disposable MariaDB only."""
from __future__ import annotations

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from test.conftest import SYNTHETIC_SENTINEL_TABLE


RETAINED_TABLES = {
    "rag_chat_jobs",
    "user_memory_facts",
    "model_runs",
    "chat_events",
    "message_feedback",
    "retrieval_results",
    "training_examples",
}


@pytest.mark.non_rag_mariadb
def test_current_native_head_retains_only_the_seven_owned_tables_and_preserves_guards(
    migrated_native_schema,
) -> None:
    with migrated_native_schema.connect() as connection:
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        trigger_rows = connection.exec_driver_sql(
            "SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()"
        ).scalars().all()
        revision = connection.exec_driver_sql(
            "SELECT version_num FROM rag_alembic_version"
        ).scalar_one()

    fixture_owned = tables - {"tabUser", SYNTHETIC_SENTINEL_TABLE, "rag_alembic_version"}
    assert fixture_owned == RETAINED_TABLES
    assert {"chats", "messages"}.isdisjoint(tables)
    # The fixture sentinel and ERP-shaped user table survive; no cutover test
    # is allowed to touch either.
    assert {"tabUser", "rag_nonrag_test_sentinel", "rag_alembic_version"} <= tables
    assert revision == "20261003_pre_dispatch_retry"
    assert "rag_memory_facts_owner_insert" in set(trigger_rows)
