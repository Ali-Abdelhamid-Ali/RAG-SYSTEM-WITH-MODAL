"""Mirrors ``alembic/versions/20261018_conversation_course_selection.py`` (M13, T15).

The revision adds one nullable ``TEXT`` column, ``rag_library_course_selection``,
to ``user_memory_facts``.  Proved here, on a MariaDB that really ran the chain:

1. the column exists at the head, nullable with no default, and nothing else
   on the table changed;
2. the round trip removes exactly it and restores it;
3. the downgrade refuses -- and changes nothing -- while any row holds a
   student's course choice;
4. a partially applied run (the column already there) completes;
5. offline, the upgrade renders and the downgrade refuses.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text

ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261018_conversation_course_selection.py"
PREVIOUS = "20261017_library_lms_content"
HEAD = "20261018_course_selection"
# ``20261019_library_lms_sync_job`` (M13 T12) follows it; the migrated fixture is there.
SCHEMA_HEAD = "20261115_retire_completion"
COLUMN = "rag_library_course_selection"


def _module():
    spec = importlib.util.spec_from_file_location("conversation_course_selection_migration", REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config():
    from alembic.config import Config

    return Config(str(ROOT / "alembic.ini"))


def _state(engine) -> dict[str, object]:
    with engine.connect() as connection:
        columns = {item["name"]: item for item in inspect(connection).get_columns("user_memory_facts")}
        return {
            "version": connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one(),
            "columns": {name: (str(item["type"]), item["nullable"], item["default"]) for name, item in columns.items()},
        }


def _offline_render(monkeypatch, action: str, revision_range: str) -> str:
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


def test_the_revision_follows_the_lms_content_revision_and_fits_the_version_column() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (HEAD, PREVIOUS)
    assert len(module.revision) <= 32
    assert module.COLUMN == COLUMN
    # The column the ORM maps is the column the revision adds.
    from scr.DB.models.user_memory_fact import UserMemoryFact

    mapped = UserMemoryFact.__table__.columns[COLUMN]
    assert mapped.nullable is True and mapped.server_default is None
    assert type(mapped.type).__name__ == "Text"


def test_the_revision_adds_no_table_trigger_or_index() -> None:
    tree = ast.parse(REVISION.read_text(encoding="utf-8"))
    called = {
        node.func.attr for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "op"
    }
    assert called <= {"add_column", "get_bind", "get_context"}


def test_offline_the_upgrade_renders_and_the_downgrade_refuses(monkeypatch) -> None:
    sql = _offline_render(monkeypatch, "upgrade", f"{PREVIOUS}:{HEAD}")
    assert f"ALTER TABLE user_memory_facts ADD COLUMN {COLUMN} TEXT" in sql
    assert "NOT NULL" not in sql and "DROP" not in sql
    with pytest.raises(RuntimeError, match="offline downgrade"):
        _offline_render(monkeypatch, "downgrade", f"{HEAD}:{PREVIOUS}")


@pytest.mark.non_rag_mariadb
def test_the_head_has_the_nullable_course_selection_column(migrated_native_schema) -> None:
    state = _state(migrated_native_schema)
    assert state["version"] == SCHEMA_HEAD
    type_name, nullable, default = state["columns"][COLUMN]
    assert type_name.upper() == "TEXT" and nullable is True and default is None


@pytest.mark.non_rag_mariadb
def test_the_round_trip_removes_and_restores_exactly_the_column(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _state(engine)
    try:
        command.downgrade(_config(), PREVIOUS)
        before = _state(engine)
        assert before["version"] == PREVIOUS
        assert COLUMN not in before["columns"]
        assert 'owner_identity_epoch' in at_head['columns']
        assert 'owner_identity_epoch' not in before['columns']
        assert {name: value for name, value in at_head["columns"].items()
                if name not in {COLUMN, 'owner_identity_epoch'}} == before["columns"]
    finally:
        command.upgrade(_config(), "head")
    assert _state(engine) == at_head


@pytest.mark.non_rag_mariadb
def test_the_upgrade_completes_when_the_column_already_exists(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _state(engine)
    try:
        command.downgrade(_config(), PREVIOUS)
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE user_memory_facts ADD COLUMN {COLUMN} TEXT NULL"))
        command.upgrade(_config(), HEAD)
    finally:
        command.upgrade(_config(), "head")
    assert _state(engine) == at_head


@pytest.mark.non_rag_mariadb
def test_the_downgrade_refuses_while_a_course_choice_exists_and_changes_nothing(migrated_native_schema) -> None:
    from sqlalchemy.orm import Session

    from alembic import command
    from scr.DB.crud.memory import ChatMemoryRepository
    from scr.DB.schemas.course_selection import CourseMenuEntry, CourseSelectionState
    from scr.stores.access.backend_client import StudentAccessContext

    engine = migrated_native_schema
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    ref = "lms-course/" + "a" * 64
    with Session(engine) as session, session.begin():
        ChatMemoryRepository(session).set_course_selection(
            access=access, state_id=uuid4(), site="synthetic.test", channel_id="thread-course-choice",
            selection=CourseSelectionState(menu=(CourseMenuEntry(ref, "Anatomy"),), selected=(ref,)),
            clear_library_binding=False,
        )
    # Step back over ``20261019_library_lms_sync_job`` first, so the refusal
    # under test is this revision's alone.
    command.downgrade(_config(), HEAD)
    at_head = _state(engine)
    with pytest.raises(RuntimeError, match="course selection exists"):
        command.downgrade(_config(), PREVIOUS)
    assert _state(engine) == at_head
    with engine.connect() as connection:
        assert connection.execute(text(
            f"SELECT COUNT(*) FROM user_memory_facts WHERE {COLUMN} IS NOT NULL"
        )).scalar_one() == 1
