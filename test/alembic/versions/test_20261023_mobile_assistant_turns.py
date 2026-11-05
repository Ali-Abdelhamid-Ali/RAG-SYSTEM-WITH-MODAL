"""``20261023_mobile_assistant_turns`` (WS3): additive owned table; the downgrade refuses turn loss."""
from __future__ import annotations

import importlib.util
import types
from pathlib import Path

import pytest
import sqlalchemy as sa

from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn

ROOT = Path(__file__).resolve().parents[3]


def _revision():
    spec = importlib.util.spec_from_file_location(
        "mobile_assistant_turns_revision", ROOT / "alembic/versions/20261023_mobile_assistant_turns.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_follows_the_inbox_cursor_and_creates_exactly_the_model_table(monkeypatch) -> None:
    module = _revision()
    assert (module.revision, module.down_revision) == ("20261023_mobile_assistant_turns", "20261022_raven_inbox_cursor")
    created: list = []
    indexes: list = []
    monkeypatch.setattr(module, "op", types.SimpleNamespace(
        create_table=lambda name, *columns, **kw: created.append((name, columns, kw)),
        create_index=lambda name, table, columns: indexes.append((name, table, tuple(columns))),
    ))
    module.upgrade()
    [(name, items, options)] = created
    columns = [item for item in items if isinstance(item, sa.Column)]
    constraints = [item for item in items if isinstance(item, sa.UniqueConstraint)]
    assert name == MobileAssistantTurn.__tablename__
    # ``conversation_id`` came later (``20261024_mobile_conversations``).
    assert [column.name for column in columns] == [
        column.name for column in MobileAssistantTurn.__table__.columns if column.name != "conversation_id"]
    assert {column.name for column in columns if column.primary_key} == {"job_id"}
    assert not any(column.foreign_keys for column in columns), "no foreign key, into ERP tables or ours"
    assert [tuple(constraint._pending_colargs) for constraint in constraints] == [("owner_user_id", "request_id")]
    assert indexes == [("ix_rag_mobile_turn_owner_created", name, ("owner_user_id", "created_at", "job_id"))]
    assert options["mysql_collate"] == "utf8mb4_unicode_ci"


@pytest.mark.parametrize(("rows", "as_sql", "message"), [
    (1, False, "refuses_turn_loss"),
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
    assert dropped == ["rag_mobile_assistant_turns"]


@pytest.mark.non_rag_mariadb
def test_the_migrated_mariadb_head_has_the_turn_table_with_its_unique_request(migrated_native_schema) -> None:
    with migrated_native_schema.connect() as connection:
        inspector = sa.inspect(connection)
        columns = {column["name"]: column for column in inspector.get_columns("rag_mobile_assistant_turns")}
        foreign_keys = inspector.get_foreign_keys("rag_mobile_assistant_turns")
        unique = inspector.get_unique_constraints("rag_mobile_assistant_turns")
    assert set(columns) == {column.name for column in MobileAssistantTurn.__table__.columns}
    assert columns["created_at"]["type"].fsp == 6
    assert foreign_keys == []
    assert [tuple(item["column_names"]) for item in unique] == [("owner_user_id", "request_id")]
