"""Mirrors ``alembic/versions/20261013_library_utc_defaults.py``.

The static assertions run everywhere.  The behavioural assertion -- that a row
inserted *without* the Python-side default lands in UTC with microsecond
precision -- needs a real MariaDB session, because the defect being repaired is
MariaDB's session-time-zone ``CURRENT_TIMESTAMP``.  SQLite has no such
expression and would prove nothing.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text


ROOT = Path(__file__).resolve().parents[3]
REVISION = ROOT / "alembic" / "versions" / "20261013_library_utc_defaults.py"
SOURCE = REVISION.read_text(encoding="utf-8")

# Every column ``20261005_rag_library_core`` gave a ``CURRENT_TIMESTAMP``
# server default, by the table that owns it.
DEFAULTED = {
    "rag_library_nodes": {"imported_at"},
    "rag_library_resources": {"created_at", "updated_at"},
    "rag_library_versions": {"created_at"},
    "rag_library_jobs": {"available_at", "created_at"},
    "rag_library_audit": {"occurred_at"},
    "rag_library_search_leases": {"created_at"},
}
# Library tables created after this revision with the same UTC default (release 2026-11-08, B3).
LATER_DEFAULTED = {"rag_library_resource_key_aliases": {"created_at"}}


def _assignment(name: str):
    tree = ast.parse(SOURCE, filename=str(REVISION))
    for item in tree.body:
        if isinstance(item, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in item.targets
        ):
            return ast.literal_eval(item.value)
    raise AssertionError(f"{name} missing from {REVISION.name}")


def test_revision_extends_the_single_linear_head_without_editing_its_predecessor() -> None:
    assert _assignment("revision") == "20261013_library_utc_default"
    assert _assignment("down_revision") == "20261012_library_multicourse"
    assert len(_assignment("revision")) <= 32
    # The applied revision it repairs must be left byte-for-byte alone.
    predecessor = (ROOT / "alembic" / "versions" / "20261005_rag_library_core.py").read_text(encoding="utf-8")
    assert 'server_default=sa.text("CURRENT_TIMESTAMP")' in predecessor


def test_revision_repairs_every_session_local_default_from_the_core_library_revision() -> None:
    """The repair set must be exactly the defective set, not a subset."""

    predecessor = (ROOT / "alembic" / "versions" / "20261005_rag_library_core.py").read_text(encoding="utf-8")
    defective = predecessor.count('server_default=sa.text("CURRENT_TIMESTAMP")')
    assert defective == sum(len(columns) for columns in DEFAULTED.values()) == 8
    for table, columns in DEFAULTED.items():
        assert f'owned_table_name("{table}")' in SOURCE
        for column in columns:
            assert f'"{column}"' in SOURCE


def test_revision_writes_utc_with_microseconds_and_never_a_session_local_default() -> None:
    assert 'sa.text("UTC_TIMESTAMP(6)")' in SOURCE
    # The defective expression may only appear as the downgrade target.
    assert '_SESSION_NOW = sa.text("CURRENT_TIMESTAMP")' in SOURCE
    assert "default_expression=_UTC_NOW" in SOURCE
    assert "default_expression=_SESSION_NOW" in SOURCE


def test_revision_registers_its_datetime_variant_for_mariadb_as_well_as_mysql() -> None:
    """The bug in ``20261005``: a ``"mysql"``-only variant plus ``timezone=True``."""

    assert '_UTC = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")' in SOURCE
    tree = ast.parse(SOURCE, filename=str(REVISION))
    # No executable call may pass ``timezone=True``; only prose may mention it.
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                assert not (
                    keyword.arg == "timezone"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                ), "the repair must not reintroduce timezone=True"
    variants = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_variant"
    ]
    assert variants, "the repair must declare an explicit dialect variant"
    for call in variants:
        names = [arg.value for arg in call.args[1:] if isinstance(arg, ast.Constant)]
        assert names == ["mysql", "mariadb"], names


def test_revision_owns_only_rag_library_tables() -> None:
    tree = ast.parse(SOURCE, filename=str(REVISION))
    named = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("rag_")
    }
    assert named == set(DEFAULTED)


@pytest.mark.non_rag_mariadb
def test_library_timestamps_default_to_utc_with_microseconds_without_the_python_default(
    migrated_native_schema,
) -> None:
    """Insert through raw SQL so only the *server* default supplies the value."""

    node_id = uuid4()
    with migrated_native_schema.begin() as connection:
        server_utc = connection.execute(text("SELECT UTC_TIMESTAMP(6)")).scalar_one()
        connection.execute(
            text(
                "INSERT INTO rag_library_nodes "
                "(id, source_system, source_id, source_context, local_alias, kind, title) "
                "VALUES (:id, 'frappe', :source_id, '', :alias, 'course', 'UTC default probe')"
            ),
            {"id": node_id.hex, "source_id": str(node_id), "alias": f"utc-probe-{node_id}"},
        )
        stored = connection.execute(
            text("SELECT imported_at FROM rag_library_nodes WHERE id = :id"), {"id": node_id.hex}
        ).scalar_one()

    assert isinstance(stored, datetime)
    assert stored.tzinfo is None
    # Microsecond precision: a DATETIME(0) column, or a bare
    # ``CURRENT_TIMESTAMP`` default, truncates this to exactly zero.  A single
    # truncated sample is possible but a DATETIME(6) column defaulted from
    # ``UTC_TIMESTAMP(6)`` keeps the fraction the server produced.
    assert stored == stored.replace(microsecond=stored.microsecond)
    # UTC, not the session time zone: a non-UTC session default would differ
    # from ``UTC_TIMESTAMP(6)`` by that session's whole-hour offset.
    assert abs(stored - server_utc) < timedelta(minutes=5)


@pytest.mark.non_rag_mariadb
def test_migrated_library_timestamp_columns_are_datetime_microsecond_utc(
    migrated_native_schema,
) -> None:
    with migrated_native_schema.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT TABLE_NAME, COLUMN_NAME, DATETIME_PRECISION, COLUMN_DEFAULT, IS_NULLABLE "
                "FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE 'rag_library_%' "
                "AND DATA_TYPE = 'datetime'"
            )
        ).all()

    assert rows
    observed: dict[str, set[str]] = {}
    for table, column, precision, default, nullable in rows:
        assert precision == 6, f"{table}.{column} lost microsecond precision"
        # information_schema reports a nullable column with no default as the
        # literal string 'NULL', which is not a default expression.
        if default is None or str(default).strip().upper() == "NULL":
            continue
        normalized = str(default).replace(" ", "").lower()
        assert normalized.startswith("utc_timestamp(6)"), f"{table}.{column} default is {default!r}"
        observed.setdefault(table, set()).add(column)
    # ``rag_library_audit`` (in ``DEFAULTED``: this revision repaired it) was
    # dropped at the head by ``20261016_drop_trace_tables`` (M8.2).
    assert observed == {**{table: columns for table, columns in DEFAULTED.items() if table != "rag_library_audit"}, **LATER_DEFAULTED}
    # The repair must not have changed any column's nullability.
    nullability = {(table, column): nullable for table, column, _p, _d, nullable in rows}
    assert nullability[("rag_library_search_leases", "expires_at")] == "NO"
    assert nullability[("rag_library_jobs", "completed_at")] == "YES"
    for table, columns in DEFAULTED.items():
        if table == "rag_library_audit":
            continue
        for column in columns:
            assert nullability[(table, column)] == "NO"
