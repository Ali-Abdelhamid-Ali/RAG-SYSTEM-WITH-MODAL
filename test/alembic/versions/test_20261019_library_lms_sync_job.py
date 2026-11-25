"""Mirrors ``alembic/versions/20261019_library_lms_sync_job.py`` (M13, T12).

The revision makes ``rag_library_jobs.resource_id``/``version_id`` nullable for
an ``lms_sync`` job only (one CHECK) and adds the nullable ``lms_sync_targets``
scope column.  Proved here, on a MariaDB that really ran the chain:

1. at the head the two locators are nullable, the column exists, and the
   CHECK refuses every row shape it should (a sync naming a version, any
   other job without one, a version job with a sync scope);
2. the round trip restores exactly the earlier table;
3. the downgrade refuses -- and changes nothing -- while an ``lms_sync`` row
   exists;
4. a partially applied run completes;
5. offline, the upgrade renders and the downgrade refuses;
6. the ORM's CHECK predicate is the revision's, verbatim.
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
from sqlalchemy.exc import DBAPIError

ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261019_library_lms_sync_job.py"
PREVIOUS = "20261018_course_selection"
HEAD = "20261019_library_lms_sync_job"
SCHEMA_HEAD = CURRENT_SCHEMA_REVISION


def _module():
    spec = importlib.util.spec_from_file_location("library_lms_sync_job_migration", REVISION)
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
            "columns": {
                item["name"]: (str(item["type"]), item["nullable"])
                for item in inspector.get_columns("rag_library_jobs")
            },
            "checks": {item["name"] for item in inspector.get_check_constraints("rag_library_jobs")},
            "foreign_keys": sorted(
                (tuple(item["constrained_columns"]), item["referred_table"], (item.get("options") or {}).get("ondelete"))
                for item in inspector.get_foreign_keys("rag_library_jobs")
            ),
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


def _version_row(engine) -> tuple[str, str]:
    resource_id, version_id = str(uuid4()), str(uuid4())
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO rag_library_resources (id, scope, course_ref, title, created_by_user_id) "
            "VALUES (:id, 'public', 'lms-course/synthetic', 'Lecture', 'moderator')"
        ), {"id": resource_id})
        connection.execute(text(
            "INSERT INTO rag_library_versions (id, resource_id, version_number, original_retention, created_by_user_id) "
            "VALUES (:id, :resource, 1, 'academic_ephemeral', 'moderator')"
        ), {"id": version_id, "resource": resource_id})
    return resource_id, version_id


def _insert_job(engine, *, kind: str, resource_id: str | None, version_id: str | None, targets: str | None = None) -> None:
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO rag_library_jobs (id, job_key, resource_id, version_id, kind, lms_sync_targets) "
            "VALUES (:id, :key, :resource, :version, :kind, :targets)"
        ), {"id": str(uuid4()), "key": uuid4().hex, "resource": resource_id, "version": version_id,
            "kind": kind, "targets": targets})


def test_the_revision_follows_the_course_selection_revision_and_fits_the_version_column() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (HEAD, PREVIOUS)
    assert len(module.revision) <= 32
    from scr.DB.models.rag_library import LMS_SYNC_JOB_TARGET_PREDICATE, RagLibraryJob

    assert module.PREDICATE == LMS_SYNC_JOB_TARGET_PREDICATE
    table = RagLibraryJob.__table__
    assert table.columns["resource_id"].nullable and table.columns["version_id"].nullable
    assert table.columns[module.COLUMN].nullable and type(table.columns[module.COLUMN].type).__name__ == "Text"
    assert module.CHECK in {constraint.name for constraint in table.constraints}


def test_the_revision_names_no_table_with_a_literal() -> None:
    tree = ast.parse(REVISION.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == "op" and node.func.attr in {"add_column", "alter_column", "create_check_constraint", "drop_constraint"}:
            table_argument = node.args[1] if node.func.attr in {"create_check_constraint", "drop_constraint"} else node.args[0]
            assert isinstance(table_argument, ast.Name), "every table name comes from owned_table_name"


def test_offline_the_upgrade_renders_and_the_downgrade_refuses(monkeypatch) -> None:
    sql = _offline_render(monkeypatch, "upgrade", f"{PREVIOUS}:{HEAD}")
    assert "ALTER TABLE rag_library_jobs ADD COLUMN lms_sync_targets TEXT" in sql
    assert "ALTER TABLE rag_library_jobs MODIFY resource_id" in sql and "ALTER TABLE rag_library_jobs MODIFY version_id" in sql
    assert "ck_rag_library_jobs_lms_sync_target" in sql
    assert "DROP" not in sql
    with pytest.raises(RuntimeError, match="offline downgrade"):
        _offline_render(monkeypatch, "downgrade", f"{HEAD}:{PREVIOUS}")


@pytest.mark.non_rag_mariadb
def test_the_head_lets_only_an_lms_sync_job_have_no_version(migrated_native_schema) -> None:
    engine = migrated_native_schema
    state = _state(engine)
    assert state["version"] == SCHEMA_HEAD
    assert state["columns"]["resource_id"][1] is True and state["columns"]["version_id"][1] is True
    assert state["columns"]["lms_sync_targets"] == ("TEXT", True)
    assert "ck_rag_library_jobs_lms_sync_target" in state["checks"]
    # The cascades are the ones the locators always had.
    assert {(columns, ondelete) for columns, _table, ondelete in state["foreign_keys"]} >= {
        (("resource_id",), "CASCADE"), (("version_id",), "CASCADE"),
    }
    resource_id, version_id = _version_row(engine)
    _insert_job(engine, kind="lms_sync", resource_id=None, version_id=None, targets='{"lessons":["l1"]}')
    _insert_job(engine, kind="index", resource_id=resource_id, version_id=version_id)
    for kind, resource, version, targets in (
        ("lms_sync", resource_id, version_id, None),
        ("lms_sync", None, version_id, None),
        ("index", None, None, None),
        ("cleanup", resource_id, None, None),
        ("index", resource_id, version_id, '{"lessons":[]}'),
    ):
        with pytest.raises(DBAPIError):
            _insert_job(engine, kind=kind, resource_id=resource, version_id=version, targets=targets)


@pytest.mark.non_rag_mariadb
def test_the_round_trip_restores_exactly_the_earlier_table(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _state(engine)
    try:
        command.downgrade(_config(), PREVIOUS)
        before = _state(engine)
        assert before["version"] == PREVIOUS
        assert "lms_sync_targets" not in before["columns"]
        assert before["columns"]["resource_id"][1] is False and before["columns"]["version_id"][1] is False
        assert "ck_rag_library_jobs_lms_sync_target" not in before["checks"]
        assert before["foreign_keys"] == at_head["foreign_keys"]
    finally:
        command.upgrade(_config(), "head")
    assert _state(engine) == at_head


@pytest.mark.non_rag_mariadb
def test_the_upgrade_completes_when_part_of_it_already_ran(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _state(engine)
    try:
        command.downgrade(_config(), PREVIOUS)
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE rag_library_jobs ADD COLUMN lms_sync_targets TEXT NULL"))
            connection.execute(text("ALTER TABLE rag_library_jobs MODIFY resource_id UUID NULL"))
        command.upgrade(_config(), HEAD)
    finally:
        command.upgrade(_config(), "head")
    assert _state(engine) == at_head


@pytest.mark.non_rag_mariadb
def test_the_downgrade_refuses_while_an_lms_sync_job_exists_and_changes_nothing(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    # Isolate this historical downgrade from the later browser-auth revision.
    command.downgrade(_config(), HEAD)
    _insert_job(engine, kind="lms_sync", resource_id=None, version_id=None)
    at_head = _state(engine)
    with pytest.raises(RuntimeError, match="LMS sync job exists"):
        command.downgrade(_config(), PREVIOUS)
    assert _state(engine) == at_head
