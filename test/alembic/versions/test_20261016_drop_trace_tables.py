"""Mirrors ``alembic/versions/20261016_drop_trace_tables.py`` (M8.2, 2026-10-12).

The owner's decision dropped the four pure logging tables (``model_runs``,
``chat_events``, ``training_examples``, ``rag_library_audit``) and
``retrieval_results.model_run_id``.  Proved here on a MariaDB that really ran
the chain:

1. at the head the four tables, the column, its index and its foreign key are
   gone, and the six remaining triggers (``user_memory_facts``,
   ``message_feedback``, ``retrieval_results``) are untouched;
2. the downgrade restores the four tables empty, with their 12-trigger
   schema, the column, its index and its ``ON DELETE SET NULL`` key -- and the
   upgrade after it drops recorded trace rows while keeping the retrieval row
   (and its ``cited`` flag) that pointed at one;
3. both directions render offline;
4. every table the revision names goes through the ownership guard.
"""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import ast
import contextlib
import importlib.util
import io
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261016_drop_trace_tables.py"
SOURCE = REVISION.read_text(encoding="utf-8")
PREVIOUS = "20261015_retrieval_cited"
HEAD = "20261016_drop_trace_tables"
# ``20261017_library_lms_content`` and ``20261018_course_selection`` (M13)
# follow it; the migrated fixture is at the latter.
SCHEMA_HEAD = CURRENT_SCHEMA_REVISION
TRACE_TABLES = {"model_runs", "chat_events", "training_examples", "rag_library_audit"}


def _module():
    spec = importlib.util.spec_from_file_location("drop_trace_tables_migration", REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config():
    from alembic.config import Config

    return Config(str(ROOT / "alembic.ini"))


def _state(engine) -> dict[str, object]:
    with engine.connect() as connection:
        inspector = inspect(connection)
        return {
            "version": connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one(),
            "tables": set(inspector.get_table_names()),
            "retrieval_columns": {item["name"] for item in inspector.get_columns("retrieval_results")},
            "retrieval_indexes": {item["name"] for item in inspector.get_indexes("retrieval_results")},
            "retrieval_keys": [
                (item["constrained_columns"], item["referred_table"], (item.get("options") or {}).get("ondelete"))
                for item in inspector.get_foreign_keys("retrieval_results")
            ],
            "triggers": dict(connection.execute(text(
                "SELECT TRIGGER_NAME, ACTION_STATEMENT FROM information_schema.TRIGGERS "
                "WHERE TRIGGER_SCHEMA = DATABASE() ORDER BY TRIGGER_NAME"
            )).all()),
        }


def _offline_render(monkeypatch, action: str, revision_range: str) -> str:
    from alembic import command

    from scr.DB.config import DatabaseSettings

    monkeypatch.setattr(
        DatabaseSettings,
        "from_environment",
        classmethod(lambda cls, *args, **kwargs: DatabaseSettings(
            "mysql+pymysql://synthetic:synthetic@127.0.0.1:3306/synthetic"
        )),
    )
    rendered = io.StringIO()
    with contextlib.redirect_stdout(rendered):
        getattr(command, action)(_config(), revision_range, sql=True)
    return rendered.getvalue()


def test_revision_extends_the_single_linear_head() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (HEAD, PREVIOUS)
    assert len(module.revision) <= 32
    assert set(module._DROP_ORDER) == set(module._CREATE_ORDER) == set(module._TABLE_DDL) == TRACE_TABLES
    # Children before parents, both ways.
    assert module._DROP_ORDER.index("training_examples") < module._DROP_ORDER.index("model_runs")
    assert module._CREATE_ORDER.index("model_runs") < module._CREATE_ORDER.index("training_examples")
    assert set(module._TRIGGER_PREDICATES) == {"model_runs", "chat_events", "training_examples"}


def test_every_table_goes_through_the_ownership_guard() -> None:
    tree = ast.parse(SOURCE, filename=str(REVISION))
    table_argument = {
        "drop_table": 0, "drop_constraint": 1, "drop_column": 0, "create_index": 1, "create_foreign_key": 1,
    }
    literals: list[str] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "op"
        ):
            continue
        position = table_argument.get(node.func.attr)
        if position is None:
            continue
        argument = node.args[position] if len(node.args) > position else None
        assert argument is not None
        if isinstance(argument, ast.Constant):
            literals.append(f"op.{node.func.attr}({argument.value!r})")
    assert literals == []
    assert SOURCE.count("owned_table_name(") >= 8


def test_both_directions_render_offline(monkeypatch) -> None:
    upgrade = _offline_render(monkeypatch, "upgrade", f"{PREVIOUS}:{HEAD}")
    for statement in (
        "ALTER TABLE retrieval_results DROP FOREIGN KEY retrieval_results_ibfk_3",
        "DROP INDEX ix_retrieval_results_run_rank ON retrieval_results",
        "ALTER TABLE retrieval_results DROP COLUMN model_run_id",
        "DROP TABLE training_examples", "DROP TABLE model_runs", "DROP TABLE chat_events",
        "DROP TABLE rag_library_audit",
    ):
        assert statement in upgrade, statement
    downgrade = _offline_render(monkeypatch, "downgrade", f"{HEAD}:{PREVIOUS}")
    for table in TRACE_TABLES:
        assert f"CREATE TABLE `{table}`" in downgrade
    assert downgrade.count("CREATE TRIGGER") == 6
    assert "ADD COLUMN `model_run_id` uuid DEFAULT NULL AFTER `retrieval_request_id`" in downgrade
    assert "REFERENCES model_runs (id) ON DELETE SET NULL" in downgrade


@pytest.mark.non_rag_mariadb
def test_the_head_has_no_trace_table_column_key_or_trigger(migrated_native_schema) -> None:
    state = _state(migrated_native_schema)
    assert state["version"] == SCHEMA_HEAD
    assert TRACE_TABLES.isdisjoint(state["tables"])
    assert "model_run_id" not in state["retrieval_columns"]
    assert "ix_retrieval_results_run_rank" not in state["retrieval_indexes"]
    assert state["retrieval_keys"] == []
    assert set(state["triggers"]) == {
        "rag_memory_facts_owner_insert", "rag_memory_facts_owner_update",
        "rag_message_feedback_provenance_insert", "rag_message_feedback_provenance_update",
        "rag_retrieval_results_provenance_insert", "rag_retrieval_results_provenance_update",
    }
    # ``cited`` (product data) stays.
    assert "cited" in state["retrieval_columns"]


@pytest.mark.non_rag_mariadb
def test_the_round_trip_restores_the_empty_trace_schema_and_drops_recorded_rows(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _state(engine)
    run_id, retrieval_id = str(uuid4()), str(uuid4())
    try:
        command.downgrade(_config(), PREVIOUS)
        restored = _state(engine)
        assert restored["version"] == PREVIOUS
        assert TRACE_TABLES <= restored["tables"]
        assert "model_run_id" in restored["retrieval_columns"]
        assert "ix_retrieval_results_run_rank" in restored["retrieval_indexes"]
        assert restored["retrieval_keys"] == [(["model_run_id"], "model_runs", "SET NULL")]
        assert len(restored["triggers"]) == 12
        # The untouched triggers are byte-identical across the round trip.
        assert {name: body for name, body in restored["triggers"].items() if name in at_head["triggers"]} == at_head["triggers"]
        with engine.connect() as connection:
            for table in TRACE_TABLES:
                assert connection.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one() == 0
        # The restored triggers enforce provenance again.
        from sqlalchemy.exc import DBAPIError

        with pytest.raises(DBAPIError, match="model_runs requires legacy or complete native provenance"):
            with engine.begin() as connection:
                connection.execute(text(
                    "INSERT INTO model_runs (id, invocation_kind, outcome, provider, configured_model) "
                    "VALUES (:id, 'answer', 'succeeded', 'gateway', 'synthetic-model')"
                ), {"id": str(uuid4())})
        # Record a legacy-shaped run and a retrieval row that points at it.
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO model_runs (id, chat_id, invocation_kind, outcome, provider, configured_model) "
                "VALUES (:id, :chat, 'answer', 'succeeded', 'gateway', 'synthetic-model')"
            ), {"id": run_id, "chat": str(uuid4())})
            connection.execute(text(
                "INSERT INTO retrieval_results (id, chat_id, retrieval_request_id, model_run_id, provider, "
                "collection_name, chunk_id, selected_rank, cited) VALUES (:id, :chat, :request, :run, "
                "'qdrant', 'university_materials', :chunk, 1, 1)"
            ), {"id": retrieval_id, "chat": str(uuid4()), "request": str(uuid4()), "run": run_id, "chunk": uuid4().hex})
    finally:
        command.upgrade(_config(), "head")
    after = _state(engine)
    assert after == at_head
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT cited FROM retrieval_results WHERE id = :id"), {"id": retrieval_id}
        ).scalar_one() == 1
