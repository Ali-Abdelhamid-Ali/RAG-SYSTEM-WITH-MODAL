"""``20261022_raven_inbox_cursor`` (WS2): additive owned table; the downgrade refuses cursor loss."""
from __future__ import annotations

import importlib.util
import types
from pathlib import Path

import pytest
import sqlalchemy as sa

from scr.DB.models.raven_inbox_cursor import RavenInboxCursor

ROOT = Path(__file__).resolve().parents[3]


def _revision():
    spec = importlib.util.spec_from_file_location("raven_inbox_cursor_revision", ROOT / "alembic/versions/20261022_raven_inbox_cursor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_follows_the_feedback_cursor_and_creates_exactly_the_model_table(monkeypatch) -> None:
    module = _revision()
    assert (module.revision, module.down_revision) == ("20261022_raven_inbox_cursor", "20261021_native_feedback_cursor")
    created: list = []
    monkeypatch.setattr(module, "op", types.SimpleNamespace(create_table=lambda name, *columns, **kw: created.append((name, columns, kw))))
    module.upgrade()
    [(name, columns, options)] = created
    assert name == RavenInboxCursor.__tablename__
    historical = {"consumer", "site", "cursor_modified", "cursor_message_id", "lease_owner",
                  "lease_expires_at", "updated_at"}
    assert {column.name for column in columns} == historical
    assert historical <= set(RavenInboxCursor.__table__.columns.keys())
    assert {column.name for column in columns if column.primary_key} == {"consumer"}
    assert not any(column.foreign_keys for column in columns), "no foreign key, into ERP tables or ours"
    assert options["mysql_collate"] == "utf8mb4_unicode_ci"


@pytest.mark.parametrize(("rows", "as_sql", "message"), [
    (1, False, "refuses_cursor_loss"),
    (0, True, "requires_empty_table"),
])
def test_the_downgrade_refuses_before_any_ddl(monkeypatch, rows, as_sql, message) -> None:
    module = _revision()
    dropped: list = []
    bind = types.SimpleNamespace(scalar=lambda _query: rows)
    monkeypatch.setattr(module, "op", types.SimpleNamespace(
        get_context=lambda: types.SimpleNamespace(as_sql=as_sql), get_bind=lambda: bind, drop_table=dropped.append))
    with pytest.raises(RuntimeError, match=message):
        module.downgrade()
    assert dropped == []


def test_an_empty_table_is_dropped(monkeypatch) -> None:
    module = _revision()
    dropped: list = []
    monkeypatch.setattr(module, "op", types.SimpleNamespace(
        get_context=lambda: types.SimpleNamespace(as_sql=False), get_bind=lambda: types.SimpleNamespace(scalar=lambda _q: 0),
        drop_table=dropped.append))
    module.downgrade()
    assert dropped == ["rag_raven_inbox_cursors"]


@pytest.mark.non_rag_mariadb
def test_the_migrated_mariadb_head_has_the_cursor_table_with_microsecond_times(migrated_native_schema) -> None:
    with migrated_native_schema.connect() as connection:
        columns = {column["name"]: column for column in sa.inspect(connection).get_columns("rag_raven_inbox_cursors")}
        foreign_keys = sa.inspect(connection).get_foreign_keys("rag_raven_inbox_cursors")
    assert set(columns) == {column.name for column in RavenInboxCursor.__table__.columns}
    assert columns["cursor_modified"]["type"].fsp == 6 and columns["lease_expires_at"]["type"].fsp == 6
    assert foreign_keys == []
