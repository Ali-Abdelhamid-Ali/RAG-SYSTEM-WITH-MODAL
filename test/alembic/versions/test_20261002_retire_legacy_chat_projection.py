"""Mirrors the destructive guards in 20261002_retire_legacy_chat_projection.py."""
from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect


@pytest.mark.non_rag_mariadb
def test_retire_legacy_projection_downgrade_refuses_to_recreate_dropped_tables(
    migrated_native_schema,
) -> None:
    root = Path(__file__).resolve().parents[3]
    with pytest.raises(RuntimeError, match="intentionally not recreated"):
        command.downgrade(Config(str(root / "alembic.ini")), "20261001_raven_source_revision")
    with migrated_native_schema.connect() as connection:
        tables = set(inspect(connection).get_table_names())
        revision = connection.exec_driver_sql("SELECT version_num FROM rag_alembic_version").scalar_one()
    assert {"chats", "messages"}.isdisjoint(tables)
    assert revision == "20261002_retire_legacy_chat"
