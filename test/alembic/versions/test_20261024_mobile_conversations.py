"""``20261024_mobile_conversations`` (M1): one nullable column; the downgrade refuses conversation loss."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
import types
from pathlib import Path

import pytest
import sqlalchemy as sa

from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn

ROOT = Path(__file__).resolve().parents[3]


def _revision():
    spec = importlib.util.spec_from_file_location(
        "mobile_conversations_revision", ROOT / "alembic/versions/20261024_mobile_conversations.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _op(*, as_sql: bool, columns: set[str], probe=None, added=None):
    bind = types.SimpleNamespace(execute=lambda query: types.SimpleNamespace(first=lambda: probe))
    return types.SimpleNamespace(
        get_context=lambda: types.SimpleNamespace(as_sql=as_sql), get_bind=lambda: bind,
        add_column=lambda table, column: added.append((table, column)) if added is not None else None,
    ), bind


def test_the_revision_follows_the_turn_table_and_adds_the_models_nullable_column(monkeypatch) -> None:
    module = _revision()
    assert (module.revision, module.down_revision) == ("20261024_mobile_conversations", "20261023_mobile_assistant_turns")
    added: list = []
    op, _bind = _op(as_sql=False, columns=set(), added=added)
    monkeypatch.setattr(module, "op", op)
    monkeypatch.setattr(module, "_columns", lambda bind: {"job_id"})
    module.upgrade()
    [(table, column)] = added
    model = MobileAssistantTurn.__table__.columns["conversation_id"]
    assert table == "rag_mobile_assistant_turns" and column.name == "conversation_id"
    assert column.nullable and model.nullable and column.type.length == model.type.length == 36
    assert not column.foreign_keys


def test_a_partially_applied_upgrade_completes_without_a_second_column(monkeypatch) -> None:
    module = _revision()
    added: list = []
    op, _bind = _op(as_sql=False, columns=set(), added=added)
    monkeypatch.setattr(module, "op", op)
    monkeypatch.setattr(module, "_columns", lambda bind: {"conversation_id"})
    module.upgrade()
    assert added == []


@pytest.mark.parametrize(("as_sql", "probe", "message"), [
    (True, None, "requires_proof"),
    (False, (1,), "refuses_conversation_loss"),
])
def test_the_downgrade_refuses_before_any_ddl(monkeypatch, as_sql, probe, message) -> None:
    module = _revision()
    dropped: list = []
    op, _bind = _op(as_sql=as_sql, columns={"conversation_id"}, probe=probe)
    monkeypatch.setattr(module, "op", op)
    monkeypatch.setattr(module, "_columns", lambda bind: {"conversation_id"})
    monkeypatch.setattr(module, "_drop_column_reclaiming_row_size", lambda *args: dropped.append(args))
    with pytest.raises(RuntimeError, match=message):
        module.downgrade()
    assert dropped == []


def test_a_column_with_no_conversation_is_dropped(monkeypatch) -> None:
    module = _revision()
    dropped: list = []
    op, bind = _op(as_sql=False, columns={"conversation_id"}, probe=None)
    monkeypatch.setattr(module, "op", op)
    monkeypatch.setattr(module, "_columns", lambda bind: {"conversation_id"})
    monkeypatch.setattr(module, "_drop_column_reclaiming_row_size", lambda *args: dropped.append(args))
    module.downgrade()
    assert dropped == [(bind, "rag_mobile_assistant_turns", "conversation_id")]


@pytest.mark.non_rag_mariadb
def test_the_migrated_mariadb_head_has_the_nullable_conversation_column(migrated_native_schema) -> None:
    with migrated_native_schema.connect() as connection:
        columns = {column["name"]: column for column in sa.inspect(connection).get_columns("rag_mobile_assistant_turns")}
        version = connection.execute(sa.text("SELECT version_num FROM rag_alembic_version")).scalar_one()
    assert version == CURRENT_SCHEMA_REVISION
    assert columns["conversation_id"]["nullable"] is True
    assert columns["conversation_id"]["type"].length == 36
