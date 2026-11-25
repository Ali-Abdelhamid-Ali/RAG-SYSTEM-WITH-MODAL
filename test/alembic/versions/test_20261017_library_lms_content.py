"""Mirrors ``alembic/versions/20261017_library_lms_content.py`` (M13, T8).

The revision adds nullable LMS columns to ``rag_library_nodes`` and
``rag_library_resources``, one index per table, a UNIQUE ``lms_source_key``
and a ``component`` CHECK.  What is proved here, on a MariaDB that really ran
the chain:

1. every new column has the mapped type and is nullable, and the indexes, the
   UNIQUE key and the CHECK exist at the head;
2. the database refuses an unknown ``component`` and a second resource with
   the same ``lms_source_key``, and accepts any number of NULL keys;
3. the round trip removes exactly what the upgrade added and restores it;
4. the downgrade refuses -- and changes nothing -- while a ``lesson`` node, an
   LMS source key, any other LMS fact or an ``lms_sync`` job exists;
5. offline, the upgrade renders and the downgrade refuses.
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
REVISION = ROOT / "alembic" / "versions" / "20261017_library_lms_content.py"
PREVIOUS = "20261016_drop_trace_tables"
HEAD = "20261017_library_lms_content"
# ``20261018_course_selection`` (M13 T15) and ``20261019_library_lms_sync_job``
# (M13 T12) follow it; the migrated fixture is there.
SCHEMA_HEAD = CURRENT_SCHEMA_REVISION

NODE_COLUMNS = {
    "sort_order": "INTEGER",
    "source_modified": "DATETIME",
    "source_digest": "CHAR(64)",
    "lms_course_ref": "VARCHAR(255)",
}
# Added to rag_library_resources by later revisions (release 2026-11-08: B3, B10).
LATER_RESOURCE_COLUMNS = {"private_content_key", "owner_identity_epoch", "retitle_token"}
RESOURCE_COLUMNS = {
    "component": "VARCHAR(24)",
    "lesson_ref": "VARCHAR(255)",
    "lms_source_key": "VARCHAR(255)",
    "source_digest": "CHAR(64)",
    "source_modified": "DATETIME",
}


def _module():
    spec = importlib.util.spec_from_file_location("library_lms_content_migration", REVISION)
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
            "node_columns": {item["name"]: item for item in inspector.get_columns("rag_library_nodes")},
            "resource_columns": {item["name"]: item for item in inspector.get_columns("rag_library_resources")},
            "node_indexes": {item["name"]: tuple(item["column_names"]) for item in inspector.get_indexes("rag_library_nodes")},
            "resource_indexes": {
                item["name"]: (tuple(item["column_names"]), bool(item.get("unique")))
                for item in inspector.get_indexes("rag_library_resources")
            },
            "resource_checks": {item["name"] for item in inspector.get_check_constraints("rag_library_resources")},
        }


def _comparable(state: dict[str, object]) -> dict[str, object]:
    """Column type names and nullability only (reflected objects are not comparable)."""
    return {
        **state,
        "node_columns": {name: (str(item["type"]), item["nullable"]) for name, item in state["node_columns"].items()},
        "resource_columns": {name: (str(item["type"]), item["nullable"]) for name, item in state["resource_columns"].items()},
    }


def _insert_users(engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('moderator')"))


def _insert_node(engine, *, kind: str = "course", **extra) -> str:
    node_id = str(uuid4())
    columns = {"id": node_id, "source_system": "lms", "source_id": uuid4().hex, "local_alias": f"alias/{uuid4().hex}",
               "kind": kind, "title": "Synthetic", **extra}
    names = ", ".join(columns)
    values = ", ".join(f":{name}" for name in columns)
    with engine.begin() as connection:
        connection.execute(text(f"INSERT INTO rag_library_nodes ({names}) VALUES ({values})"), columns)
    return node_id


def _insert_resource(engine, **extra) -> str:
    resource_id = str(uuid4())
    columns = {"id": resource_id, "scope": "public", "course_ref": "lms-course/synthetic", "title": "Lecture 1",
               "created_by_user_id": "moderator", **extra}
    names = ", ".join(columns)
    values = ", ".join(f":{name}" for name in columns)
    with engine.begin() as connection:
        connection.execute(text(f"INSERT INTO rag_library_resources ({names}) VALUES ({values})"), columns)
    return resource_id


def _insert_lms_sync_job(engine) -> None:
    resource_id = _insert_resource(engine)
    version_id = str(uuid4())
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO rag_library_versions (id, resource_id, version_number, original_retention, created_by_user_id) "
            "VALUES (:id, :resource, 1, 'academic_ephemeral', 'moderator')"
        ), {"id": version_id, "resource": resource_id})
        connection.execute(text(
            "INSERT INTO rag_library_jobs (id, job_key, resource_id, version_id, kind) "
            "VALUES (:id, :key, :resource, :version, 'lms_sync')"
        ), {"id": str(uuid4()), "key": uuid4().hex, "resource": resource_id, "version": version_id})


def test_revision_extends_the_single_linear_head() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (HEAD, PREVIOUS)
    assert len(module.revision) <= 32
    assert set(module.NODE_COLUMNS) == set(NODE_COLUMNS)
    assert set(module.RESOURCE_COLUMNS) == set(RESOURCE_COLUMNS)


def test_every_table_argument_comes_from_the_ownership_guard() -> None:
    """No ``op`` call names a table with a string literal, and no raw SQL runs through ``op``."""
    tree = ast.parse(REVISION.read_text(encoding="utf-8"), filename=str(REVISION))
    operations = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "op"
        and node.func.attr not in {"get_bind", "get_context"}
    ]
    assert operations
    assert all(node.func.attr != "execute" for node in operations)
    positional_table = {"add_column": 0, "create_index": 1, "create_unique_constraint": 1,
                        "create_check_constraint": 1, "drop_constraint": 1}
    for call in operations:
        if call.func.attr in positional_table:
            argument = call.args[positional_table[call.func.attr]]
        else:
            argument = next(keyword.value for keyword in call.keywords if keyword.arg == "table_name")
        assert not isinstance(argument, ast.Constant), ast.unparse(call)


def test_the_model_declares_the_same_nullable_columns_and_constraints() -> None:
    from scr.DB.models.rag_library import LMS_RESOURCE_COMPONENTS, RagLibraryNode, RagLibraryResource
    from scr.stores.library import contracts

    nodes = RagLibraryNode.__table__
    resources = RagLibraryResource.__table__
    for table, expected in ((nodes, NODE_COLUMNS), (resources, RESOURCE_COLUMNS)):
        for name in expected:
            assert table.c[name].nullable is True
            assert table.c[name].server_default is None
    assert nodes.c.source_digest.type.length == resources.c.source_digest.type.length == 64
    assert {index.name for index in nodes.indexes} >= {"ix_rag_library_nodes_lms_course"}
    assert {index.name for index in resources.indexes} >= {"ix_rag_library_resources_lesson"}
    names = {constraint.name for constraint in resources.constraints}
    assert {"uq_rag_library_resources_lms_source_key", "ck_rag_library_resources_component"} <= names
    # One vocabulary in three places: the ORM, the core contracts and the CHECK.
    assert set(LMS_RESOURCE_COMPONENTS) == contracts.LMS_RESOURCE_COMPONENTS
    predicate = _module()._COMPONENT_PREDICATE
    assert all(f"'{component}'" in predicate for component in LMS_RESOURCE_COMPONENTS)
    assert predicate.count("'") == 2 * len(LMS_RESOURCE_COMPONENTS)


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


def test_the_upgrade_renders_offline_as_additive_ddl(monkeypatch) -> None:
    sql = _offline_render(monkeypatch, "upgrade", f"{PREVIOUS}:{HEAD}")
    for name in NODE_COLUMNS:
        assert f"ALTER TABLE rag_library_nodes ADD COLUMN {name}" in sql
    for name in RESOURCE_COLUMNS:
        assert f"ALTER TABLE rag_library_resources ADD COLUMN {name}" in sql
    assert "CREATE INDEX ix_rag_library_nodes_lms_course" in sql
    assert "CREATE INDEX ix_rag_library_resources_lesson" in sql
    assert "uq_rag_library_resources_lms_source_key UNIQUE (lms_source_key)" in sql
    assert "ck_rag_library_resources_component CHECK" in sql
    statements = [line for line in sql.splitlines() if line and not line.startswith("--")]
    assert not any("DROP " in line.upper() for line in statements)


def test_the_downgrade_refuses_to_render_offline(monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="offline downgrade"):
        _offline_render(monkeypatch, "downgrade", f"{HEAD}:{PREVIOUS}")


@pytest.mark.non_rag_mariadb
def test_the_head_has_every_lms_column_index_key_and_check(migrated_native_schema) -> None:
    state = _state(migrated_native_schema)
    assert state["version"] == SCHEMA_HEAD
    for columns, expected in ((state["node_columns"], NODE_COLUMNS), (state["resource_columns"], RESOURCE_COLUMNS)):
        for name, type_name in expected.items():
            assert columns[name]["nullable"] is True
            assert columns[name]["default"] is None
            assert str(columns[name]["type"]).upper().startswith(type_name), (name, columns[name]["type"])
    assert state["node_columns"]["source_modified"]["type"].fsp == 6
    assert state["resource_columns"]["source_modified"]["type"].fsp == 6
    assert state["node_indexes"]["ix_rag_library_nodes_lms_course"] == ("lms_course_ref", "kind", "id")
    assert state["resource_indexes"]["ix_rag_library_resources_lesson"] == (("lesson_ref", "id"), False)
    assert state["resource_indexes"]["uq_rag_library_resources_lms_source_key"] == (("lms_source_key",), True)
    assert "ck_rag_library_resources_component" in state["resource_checks"]


@pytest.mark.non_rag_mariadb
def test_the_database_enforces_the_component_vocabulary_and_one_resource_per_source_key(migrated_native_schema) -> None:
    engine = migrated_native_schema
    _insert_users(engine)
    for component in ("notes", "slides", "document", "video_transcript"):
        _insert_resource(engine, component=component, lms_source_key=f"File:{component}")
    # Uploaded files carry no key: any number of NULLs is allowed.
    _insert_resource(engine)
    _insert_resource(engine)
    with pytest.raises(DBAPIError):
        _insert_resource(engine, component="video", lms_source_key="File:other")
    with pytest.raises(DBAPIError, match="Duplicate entry"):
        _insert_resource(engine, component="slides", lms_source_key="File:slides")
    # ``utf8mb4_unicode_ci``: Frappe treats these as one document name, so do we.
    with pytest.raises(DBAPIError, match="Duplicate entry"):
        _insert_resource(engine, component="slides", lms_source_key="FILE:SLIDES")


@pytest.mark.non_rag_mariadb
def test_the_round_trip_removes_and_restores_exactly_the_lms_schema(migrated_native_schema) -> None:
    from alembic import command

    engine = migrated_native_schema
    at_head = _comparable(_state(engine))
    try:
        command.downgrade(_config(), PREVIOUS)
        before = _comparable(_state(engine))
        assert before["version"] == PREVIOUS
        assert set(NODE_COLUMNS).isdisjoint(before["node_columns"])
        assert set(RESOURCE_COLUMNS).isdisjoint(before["resource_columns"])
        assert "ix_rag_library_nodes_lms_course" not in before["node_indexes"]
        assert {"ix_rag_library_resources_lesson", "uq_rag_library_resources_lms_source_key"}.isdisjoint(before["resource_indexes"])
        assert "ck_rag_library_resources_component" not in before["resource_checks"]
        # Nothing else on the two tables moved.
        assert {name: value for name, value in at_head["node_columns"].items() if name not in NODE_COLUMNS} == before["node_columns"]
        assert {name: value for name, value in at_head["resource_columns"].items() if name not in set(RESOURCE_COLUMNS) | LATER_RESOURCE_COLUMNS} == before["resource_columns"]
        # A plain second round trip from the fully downgraded schema.
        command.upgrade(_config(), HEAD)
        command.downgrade(_config(), PREVIOUS)
    finally:
        command.upgrade(_config(), "head")
    assert _comparable(_state(engine)) == at_head


@pytest.mark.non_rag_mariadb
def test_the_upgrade_completes_a_partially_applied_run(migrated_native_schema) -> None:
    """MariaDB DDL is not transactional: a run can stop after some statements.

    Plant part of the revision's DDL by hand (two node columns and the node
    index; one resource column and the CHECK), then upgrade: every guarded
    branch must skip what exists and add only the rest, ending at the head.
    """
    from alembic import command

    engine = migrated_native_schema
    at_head = _comparable(_state(engine))
    try:
        command.downgrade(_config(), PREVIOUS)
        with engine.begin() as connection:
            for statement in (
                "ALTER TABLE rag_library_nodes ADD COLUMN sort_order INTEGER NULL",
                "ALTER TABLE rag_library_nodes ADD COLUMN lms_course_ref VARCHAR(255) NULL",
                "CREATE INDEX ix_rag_library_nodes_lms_course ON rag_library_nodes (lms_course_ref, kind, id)",
                "ALTER TABLE rag_library_resources ADD COLUMN component VARCHAR(24) NULL",
                "ALTER TABLE rag_library_resources ADD CONSTRAINT ck_rag_library_resources_component "
                "CHECK (component IS NULL OR component IN ('notes', 'slides', 'document', 'video_transcript'))",
            ):
                connection.execute(text(statement))
        partial = _comparable(_state(engine))
        assert partial["version"] == PREVIOUS
        assert {"sort_order", "lms_course_ref"} <= set(partial["node_columns"])
        assert "source_digest" not in partial["node_columns"]
        assert "ix_rag_library_nodes_lms_course" in partial["node_indexes"]
        assert "ck_rag_library_resources_component" in partial["resource_checks"]
        assert "uq_rag_library_resources_lms_source_key" not in partial["resource_indexes"]
        command.upgrade(_config(), "head")
        assert _comparable(_state(engine)) == at_head
    finally:
        command.upgrade(_config(), "head")
    assert _comparable(_state(engine)) == at_head


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("plant", [
    "lesson_node", "node_lms_course_ref", "node_sort_order", "resource_lms_source_key",
    "resource_lesson_ref", "resource_source_digest", "lms_sync_job",
])
def test_the_downgrade_refuses_while_lms_data_exists_and_changes_nothing(migrated_native_schema, plant: str) -> None:
    from alembic import command

    engine = migrated_native_schema
    # Step back over ``20261019_library_lms_sync_job`` and
    # ``20261018_course_selection`` first, so the refusal under test is this
    # revision's alone.  The rows are planted at this revision: from
    # ``20261019`` on, an ``lms_sync`` row may not name a resource version.
    command.downgrade(_config(), HEAD)
    _insert_users(engine)
    if plant == "lesson_node":
        _insert_node(engine, kind="lesson")
    elif plant == "node_lms_course_ref":
        _insert_node(engine, lms_course_ref="lms-course/" + "a" * 64)
    elif plant == "node_sort_order":
        _insert_node(engine, sort_order=0)
    elif plant == "resource_lms_source_key":
        _insert_resource(engine, component="notes", lms_source_key="Course Lesson:L1:body")
    elif plant == "resource_lesson_ref":
        _insert_resource(engine, lesson_ref="lesson/x")
    elif plant == "resource_source_digest":
        _insert_resource(engine, source_digest="b" * 64)
    else:
        _insert_lms_sync_job(engine)
    at_head = _comparable(_state(engine))
    assert at_head["version"] == HEAD

    with pytest.raises(RuntimeError, match="LMS library data exists"):
        command.downgrade(_config(), PREVIOUS)

    assert _comparable(_state(engine)) == at_head
