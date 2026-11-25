"""Mirrors ``alembic/versions/20261015_retrieval_cited.py``.

The revision adds one ``NOT NULL`` flag, ``retrieval_results.cited``, with a
server default of ``0``.  What is proved here, on a MariaDB that really ran
the chain:

1. the column has the mapped type, is ``NOT NULL`` and defaults to ``0``;
2. the native provenance triggers on ``retrieval_results`` are byte-identical
   before the revision, after its downgrade and after its upgrade again, and
   the schema keeps all 12 triggers;
3. the downgrade refuses while any recorded row is cited, and changes
   nothing when it refuses;
4. a row recorded before the revision reads as uncited after it, and the
   provenance trigger still rejects an incomplete native row.
"""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import ast
import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError


ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261015_retrieval_cited.py"
PREVIOUS = "20261014_local_identity_boundary"
HEAD = "20261015_retrieval_cited"
# The schema head is ``20261016_drop_trace_tables`` since M8.2: it drops the
# four trace tables and their six triggers, which its downgrade restores.
# ``20261017_library_lms_content`` (M13) and ``20261018_course_selection``
# (M13 T15) follow it and touch no trigger.
SCHEMA_HEAD = CURRENT_SCHEMA_REVISION
SCHEMA_TRIGGER_COUNT = 12
SCHEMA_HEAD_TRIGGER_COUNT = 6


def _module():
    spec = importlib.util.spec_from_file_location("retrieval_cited_migration", REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config():
    from alembic.config import Config

    return Config(str(ROOT / "alembic.ini"))


def _version(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()


def _columns(engine) -> dict[str, dict]:
    with engine.connect() as connection:
        return {item["name"]: item for item in inspect(connection).get_columns("retrieval_results")}


def _retrieval_triggers(engine) -> tuple[tuple[str, str, str, str], ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT TRIGGER_NAME, EVENT_MANIPULATION, ACTION_TIMING, ACTION_STATEMENT "
                    "FROM information_schema.TRIGGERS "
                    "WHERE TRIGGER_SCHEMA = DATABASE() AND EVENT_OBJECT_TABLE = 'retrieval_results' "
                    "ORDER BY TRIGGER_NAME"
                )
            ).all()
        )


def _schema_trigger_count(engine) -> int:
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()")
        ).scalar_one()


def _insert_legacy_row(engine, *, cited: bool | None = None) -> str:
    """Insert a legacy (chat-bound) row with raw SQL, optionally naming ``cited``."""
    row_id = str(uuid4())
    columns = "id, chat_id, retrieval_request_id, provider, collection_name, chunk_id, selected_rank"
    values = ":id, :chat_id, :request_id, 'synthetic-provider', 'student_materials_v1', :chunk_id, 1"
    parameters = {"id": row_id, "chat_id": str(uuid4()), "request_id": str(uuid4()), "chunk_id": uuid4().hex}
    if cited is not None:
        columns += ", cited"
        values += ", :cited"
        parameters["cited"] = cited
    with engine.begin() as connection:
        connection.execute(text(f"INSERT INTO retrieval_results ({columns}) VALUES ({values})"), parameters)
    return row_id


def test_revision_extends_the_single_linear_head() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (HEAD, PREVIOUS)
    assert len(module.revision) <= 32
    assert module._COLUMN == "cited"


def test_the_revision_creates_and_drops_no_trigger() -> None:
    """The column change must not touch the native provenance triggers."""
    source = REVISION.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(REVISION))
    executed = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "op"
    ]
    assert executed == []
    code = "\n".join(
        ast.get_source_segment(source, node) or ""
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
    )
    assert "TRIGGER" not in code.upper()


def _offline_render(monkeypatch, action: str, revision_range: str) -> str:
    """Render one step as SQL (``--sql``): offline mode never connects."""
    import contextlib
    import io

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


def test_the_upgrade_renders_offline_as_one_add_column(monkeypatch) -> None:
    sql = _offline_render(monkeypatch, "upgrade", f"{PREVIOUS}:{HEAD}")
    assert "ALTER TABLE retrieval_results ADD COLUMN cited BOOL NOT NULL DEFAULT 0" in sql
    assert "TRIGGER" not in sql.upper()
    assert "DROP COLUMN" not in sql.upper()


def test_the_downgrade_refuses_to_render_offline(monkeypatch) -> None:
    """A script cannot prove no row is cited, so it may not drop the column."""
    with pytest.raises(RuntimeError, match="offline downgrade"):
        _offline_render(monkeypatch, "downgrade", f"{HEAD}:{PREVIOUS}")


def test_the_model_declares_the_same_not_null_default_zero_flag() -> None:
    from scr.DB.models.retrieval_result import RetrievalResult

    column = RetrievalResult.__table__.c.cited
    assert column.nullable is False
    assert column.type.__class__.__name__ == "Boolean"
    assert str(column.server_default.arg) == "0"
    assert column.default.arg is False
    assert column.index is not True


@pytest.mark.non_rag_mariadb
def test_cited_is_a_not_null_boolean_defaulting_to_zero_at_head(migrated_native_schema) -> None:
    columns = _columns(migrated_native_schema)
    cited = columns["cited"]
    assert _version(migrated_native_schema) == SCHEMA_HEAD
    assert cited["nullable"] is False
    assert str(cited["type"]).upper() in {"TINYINT(1)", "TINYINT", "BOOL", "BOOLEAN"}
    assert str(cited["default"]).strip("'\"") == "0"


@pytest.mark.non_rag_mariadb
def test_the_round_trip_leaves_the_retrieval_triggers_identical(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _retrieval_triggers(engine)
    assert {name for name, *_ in at_head} == {
        "rag_retrieval_results_provenance_insert", "rag_retrieval_results_provenance_update",
    }
    assert {(event, timing) for _name, event, timing, _statement in at_head} == {
        ("INSERT", "BEFORE"), ("UPDATE", "BEFORE"),
    }
    assert _schema_trigger_count(engine) == SCHEMA_HEAD_TRIGGER_COUNT
    try:
        command.downgrade(_config(), PREVIOUS)
        assert _version(engine) == PREVIOUS
        assert "cited" not in _columns(engine)
        assert _retrieval_triggers(engine) == at_head
        assert _schema_trigger_count(engine) == SCHEMA_TRIGGER_COUNT
    finally:
        command.upgrade(_config(), "head")
    assert _version(engine) == SCHEMA_HEAD
    assert "cited" in _columns(engine)
    assert _retrieval_triggers(engine) == at_head
    assert _schema_trigger_count(engine) == SCHEMA_HEAD_TRIGGER_COUNT


@pytest.mark.non_rag_mariadb
def test_the_downgrade_refuses_while_cited_evidence_exists(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    _insert_legacy_row(engine, cited=False)
    cited_id = _insert_legacy_row(engine, cited=True)
    # Step back over ``20261016_drop_trace_tables`` first, so the refusal
    # under test is this revision's alone.
    command.downgrade(_config(), HEAD)
    assert _version(engine) == HEAD

    with pytest.raises(RuntimeError, match="cited retrieval evidence exists"):
        command.downgrade(_config(), PREVIOUS)

    assert _version(engine) == HEAD
    assert "cited" in _columns(engine)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT cited FROM retrieval_results WHERE id = :id"), {"id": cited_id}
        ).scalar_one() == 1


@pytest.mark.non_rag_mariadb
def test_a_row_recorded_before_the_revision_reads_as_uncited(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    try:
        command.downgrade(_config(), PREVIOUS)
        assert "cited" not in _columns(engine)
        legacy_id = _insert_legacy_row(engine)
    finally:
        command.upgrade(_config(), "head")

    assert _version(engine) == SCHEMA_HEAD
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT cited FROM retrieval_results WHERE id = :id"), {"id": legacy_id}
        ).scalar_one() == 0

    # The provenance trigger still refuses a native row with no provenance,
    # whether or not the insert names the new column.
    for parameters in ({}, {"cited": 1}):
        names = "".join(f", {name}" for name in parameters)
        values = "".join(f", :{name}" for name in parameters)
        with pytest.raises(DBAPIError, match="requires legacy or complete native provenance"):
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "INSERT INTO retrieval_results "
                        "(id, retrieval_request_id, provider, collection_name, chunk_id, selected_rank"
                        f"{names}) VALUES (:id, :request_id, 'synthetic-provider', "
                        f"'student_materials_v1', :chunk_id, 1{values})"
                    ),
                    {"id": str(uuid4()), "request_id": str(uuid4()), "chunk_id": uuid4().hex, **parameters},
                )
