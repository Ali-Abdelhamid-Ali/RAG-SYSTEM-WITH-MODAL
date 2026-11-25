"""Exercises the native-head migration for bounded pre-dispatch retries."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "retry_budget_migration",
        ROOT / "alembic/versions/20261003_pre_dispatch_retry_budget.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.non_rag_mariadb
def test_pre_dispatch_retry_budget_columns_exist_at_current_native_head(migrated_native_schema) -> None:
    """The real disposable upgrade adds both independent retry-budget fields."""

    with migrated_native_schema.connect() as connection:
        columns = {column["name"]: column for column in inspect(connection).get_columns("rag_chat_jobs")}
        revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
    assert revision == CURRENT_SCHEMA_REVISION
    assert columns["pre_dispatch_retry_count"]["nullable"] is False
    assert columns["first_pre_dispatch_at"]["nullable"] is True


def test_partial_upgrade_downgrade_guard_checks_each_present_retry_column() -> None:
    """A partial upgrade may not erase either populated retry-budget field."""

    module = _migration_module()

    class Result:
        def __init__(self, used: bool) -> None:
            self._used = used

        def first(self):
            return object() if self._used else None

    class Bind:
        def __init__(self, used: bool) -> None:
            self.used = used
            self.sql = ""

        def execute(self, statement):
            self.sql = str(statement)
            return Result(self.used)

    count_only = Bind(used=True)
    assert module._has_used_retry_state(count_only, "rag_chat_jobs", {"pre_dispatch_retry_count"}) is True
    assert "pre_dispatch_retry_count <> 0" in count_only.sql
    assert "first_pre_dispatch_at" not in count_only.sql

    timestamp_only = Bind(used=True)
    assert module._has_used_retry_state(timestamp_only, "rag_chat_jobs", {"first_pre_dispatch_at"}) is True
    assert "first_pre_dispatch_at IS NOT NULL" in timestamp_only.sql
    assert "pre_dispatch_retry_count" not in timestamp_only.sql

    assert module._has_used_retry_state(Bind(used=True), "rag_chat_jobs", set()) is False
