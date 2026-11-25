"""Exercises durable native-job correlation migration semantics."""

from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "job_correlation_migration",
        ROOT / "alembic/versions/20261004_job_correlation_context.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.non_rag_mariadb
def test_job_correlation_columns_are_nullable_at_native_head(migrated_native_schema) -> None:
    """Legacy rows remain readable while future native rows can persist lineage."""

    with migrated_native_schema.connect() as connection:
        columns = {column["name"]: column for column in inspect(connection).get_columns("rag_chat_jobs")}
        revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
    assert revision == CURRENT_SCHEMA_REVISION
    assert {name: columns[name]["nullable"] for name in ("request_id", "trace_id", "traceparent")} == {
        "request_id": True,
        "trace_id": True,
        "traceparent": True,
    }


def test_correlation_downgrade_guard_detects_any_present_non_null_column() -> None:
    """A partial migration may not discard whichever durable field was written."""

    module = _migration_module()

    class Result:
        def __init__(self, used: bool) -> None:
            self.used = used

        def first(self):
            return object() if self.used else None

    class Bind:
        def __init__(self, used: bool) -> None:
            self.used = used
            self.sql = ""

        def execute(self, statement):
            self.sql = str(statement)
            return Result(self.used)

    request_only = Bind(used=True)
    assert module._has_durable_correlation(request_only, "rag_chat_jobs", {"request_id"}) is True
    assert "request_id IS NOT NULL" in request_only.sql
    assert "trace_id" not in request_only.sql

    traceparent_only = Bind(used=True)
    assert module._has_durable_correlation(traceparent_only, "rag_chat_jobs", {"traceparent"}) is True
    assert "traceparent IS NOT NULL" in traceparent_only.sql

    assert module._has_durable_correlation(Bind(used=True), "rag_chat_jobs", set()) is False
