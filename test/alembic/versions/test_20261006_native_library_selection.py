"""Migration contract for native library-selection snapshots and citations."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _module():
    spec = importlib.util.spec_from_file_location(
        "native_library_selection_migration",
        ROOT / "alembic/versions/20261006_native_library_selection.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_library_selection_migration_is_additive_and_project_scoped() -> None:
    module = _module()
    assert module.revision == "20261006_library_select"
    assert module.down_revision == "20261005_rag_library_core"
    assert tuple(table for table, _columns in (
        ("rag_chat_jobs", module._JOB_COLUMNS),
        ("user_memory_facts", module._STATE_COLUMNS),
        ("retrieval_results", module._RESULT_COLUMNS),
    )) == ("rag_chat_jobs", "user_memory_facts", "retrieval_results")


@pytest.mark.non_rag_mariadb
def test_native_library_selection_columns_match_all_mapped_types_and_nullability(migrated_native_schema) -> None:
    """A fresh guarded upgrade must match every selection/provenance column."""

    from scr.DB.models import RagChatJob, RetrievalResult, UserMemoryFact

    expected = {
        RagChatJob: ("rag_library_selection_json", "rag_library_selection_digest", "rag_library_selection_version", "answer_reason"),
        UserMemoryFact: ("rag_library_course_ref", "rag_library_selection_version"),
        RetrievalResult: (
            "raven_source_revision", "rag_library_resource_id", "rag_library_version_id",
            "rag_library_page", "rag_library_scope",
        ),
    }
    with migrated_native_schema.connect() as connection:
        inspector = inspect(connection)
        revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
        for model, names in expected.items():
            actual = {column["name"]: column for column in inspector.get_columns(model.__tablename__)}
            mapped = {column.name: column for column in model.__table__.columns}
            for name in names:
                assert actual[name]["nullable"] is True
                expected_type = str(mapped[name].type.compile(dialect=connection.dialect)).upper().split(" COLLATE ", 1)[0]
                actual_type = str(actual[name]["type"]).upper()
                assert expected_type == actual_type, (model.__tablename__, name, expected_type, actual_type)
    assert revision == CURRENT_SCHEMA_REVISION


def test_native_library_selection_downgrade_guard_checks_each_partial_column(monkeypatch) -> None:
    module = _module()

    class Result:
        def first(self):
            return object()

    class Bind:
        def execute(self, _statement):
            return Result()

    monkeypatch.setattr(module, "_columns", lambda _bind, _table: {"rag_library_selection_digest"})
    assert module._has_values(Bind(), "rag_chat_jobs", {"rag_library_selection_digest"}) is True
    monkeypatch.setattr(module, "_columns", lambda _bind, _table: {"rag_library_selection_version"})
    assert module._has_values(Bind(), "user_memory_facts", {"rag_library_selection_version"}) is True
    monkeypatch.setattr(module, "_columns", lambda _bind, _table: {"rag_library_page"})
    assert module._has_values(Bind(), "retrieval_results", {"rag_library_page"}) is True
