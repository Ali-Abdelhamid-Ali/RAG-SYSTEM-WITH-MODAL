"""Applied identity-boundary revisions must never reflect future ledger tables."""
import importlib.util
from pathlib import Path

from scr.DB import alembic_ownership as registry
from scr.DB import migration as shim


def test_historical_identity_registry_keeps_its_nine_original_bindings():
    assert shim.IDENTITY_COLUMNS is registry.IDENTITY_COLUMNS
    assert registry.IDENTITY_COLUMNS == (
        ("retrieval_results", "raven_owner_user_id", registry.PURGE_ROW),
        ("message_feedback", "raven_owner_user_id", registry.PURGE_ROW),
        ("rag_chat_jobs", "owner_user_id", registry.PURGE_ROW),
        ("user_memory_facts", "user_id", registry.PURGE_ROW),
        ("user_memory_facts", "approved_by_user_id", registry.PURGE_ROW),
        ("rag_library_versions", "approved_by_user_id", registry.CLEAR_REFERENCE),
        ("rag_library_resources", "owner_user_id", registry.PURGE_ROW),
        ("rag_library_resources", "created_by_user_id", registry.RETAIN_ROW),
        ("rag_library_versions", "created_by_user_id", registry.RETAIN_ROW),
    )


def test_applied_boundary_reflects_no_later_retirement_table():
    root = Path(__file__).resolve().parents[2]
    path = root / "alembic/versions/20261014_local_identity_boundary.py"
    spec = importlib.util.spec_from_file_location("historical_identity_boundary", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    old_tables = set(revision._identity_tables())
    assert old_tables == {table for table, _, _ in shim.IDENTITY_COLUMNS}
    assert old_tables.isdisjoint(registry.CHECKPOINT_OWNED_TABLES | registry.RETIREMENT_OWNED_TABLES)
    active = {(table, column) for table, column, _ in registry.ACTIVE_IDENTITY_COLUMNS}
    assert ("rag_checkpoint_ownership", "owner_user_id") in active
    assert ("rag_identity_retirement_subjects", "owner_user_id") in active
