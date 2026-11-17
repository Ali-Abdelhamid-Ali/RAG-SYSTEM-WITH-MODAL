"""Current-head upgrade and retirement assertions for disposable MariaDB only."""
from __future__ import annotations

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from test.conftest import SYNTHETIC_SENTINEL_TABLE


# The guarded end-to-end Frappe fixture creates these external tables to
# exercise authoritative actor resolution.  They are not Alembic-owned and
# this cutover assertion must prove the migration leaves them alone.
EXTERNAL_FIXTURE_TABLES = {
    "tabHas Role",
    "tabStudent",
    "tabProgram Enrollment",
    "tabProgram Enrollment Course",
}


# LangGraph's ``PyMySQLSaver`` creates these on first use and never drops
# them, so a suite that has already run the framework-memory tests leaves them
# in the disposable schema.  They are not Alembic-owned -- that is precisely
# what this assertion is about -- and excluding them by name keeps the
# assertion a statement about *migration* ownership rather than about which
# tests happened to run first.  Without this, the test passes on a fresh schema
# and fails on the second consecutive full run.
CHECKPOINTER_TABLES = {
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoint_migrations",
}


# ``model_runs``, ``chat_events``, ``training_examples`` and
# ``rag_library_audit`` were dropped by ``20261016_drop_trace_tables`` (M8.2).
RETAINED_TABLES = {
    "rag_browser_auth_transactions", "rag_browser_auth_identities",
    "rag_browser_auth_families", "rag_browser_auth_refresh", "rag_browser_auth_access",
    "rag_browser_auth_gate", "rag_student_feedback_events", "rag_student_feedback_gate",
    "rag_raven_inbox_cursors", "rag_mobile_assistant_turns",
    # Release 2026-11-08 (B3): a private file's other staging keys.
    "rag_library_resource_key_aliases",

    "rag_chat_jobs",
    "user_memory_facts",
    "message_feedback",
    "retrieval_results",
    "rag_library_nodes",
    "rag_library_resources",
    "rag_library_versions",
    "rag_library_jobs",
    "rag_library_search_leases",
    "rag_checkpoint_ownership", "rag_identity_retirement_operations", "rag_identity_retirement_subjects",
    "rag_retirement_semantic_receipts", "rag_private_upload_reservations", "rag_mobile_image_reservations",
    "rag_retirement_checkpoint_receipts", "rag_retirement_cache_drains", "rag_retirement_sql_receipts",
    "rag_retirement_raven_manifest", "rag_retirement_raven_receipts", "rag_retirement_trace_inventory",
    "rag_retirement_trace_provider_inventory", "rag_retirement_trace_receipts", "rag_retirement_trace_scope_receipts",
    "rag_retirement_completions",
}


@pytest.mark.non_rag_mariadb
def test_current_native_head_retains_owned_tables_and_preserves_external_fixture_guards(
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

    # The minimal guarded schema needs only ``tabUser``.  A larger Frappe
    # identity fixture may add these tables, but Alembic must leave either
    # shape alone rather than requiring the larger fixture for every
    # migration round-trip.
    present_external_fixture_tables = EXTERNAL_FIXTURE_TABLES & tables
    migration_owned = tables - {
        "tabUser", SYNTHETIC_SENTINEL_TABLE, "rag_alembic_version",
        *present_external_fixture_tables, *(CHECKPOINTER_TABLES & tables),
    }
    assert migration_owned == RETAINED_TABLES
    # No ERP table may have appeared, whichever fixture shape is present.
    assert not any(name.startswith("tab") and name != "tabUser" for name in migration_owned)
    assert {"chats", "messages"}.isdisjoint(tables)
    # The fixture sentinel and ERP-shaped user table survive; no cutover test
    # is allowed to touch either.
    assert {"tabUser", "rag_nonrag_test_sentinel", "rag_alembic_version"} <= tables
    assert revision == "20261115_retire_completion"
    assert "rag_memory_facts_owner_insert" in set(trigger_rows)
