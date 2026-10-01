from __future__ import annotations

from contextlib import AbstractContextManager
from types import SimpleNamespace
from uuid import UUID

import pytest

import scr.integrations.raven_persistence as persistence


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _SchemaSession(AbstractContextManager):
    def __init__(self, *, columns: dict[str, set[str]], revision: str) -> None:
        self._columns = columns
        self._revision = revision
        self.connection_value = SimpleNamespace(dialect=SimpleNamespace(name="mariadb"))
        self.column_queries = 0
        self.revision_queries = 0

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        return False

    def connection(self):
        return self.connection_value

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if "information_schema.columns" in sql:
            self.column_queries += 1
            requested = set(parameters["table_names"])
            return [
                (table, column)
                for table, columns in self._columns.items()
                if table in requested
                for column in columns
            ]
        if "rag_alembic_version" in sql:
            self.revision_queries += 1
            return _ScalarResult(self._revision)
        raise AssertionError(f"unexpected read-only metadata statement: {sql}")


def _native_columns() -> dict[str, set[str]]:
    return {
        table: set(columns)
        for table, columns in persistence._REQUIRED_NATIVE_SCHEMA.items()
    }


def test_native_persistence_switch_accepts_only_explicit_truthy_values(monkeypatch) -> None:
    for value in ("1", "true", "TRUE", " yes ", "On"):
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", value)
        assert persistence._native_persistence_enabled() is True
    for value in ("", "0", "false", "enabled", "true \\nnot-really"):
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", value)
        assert persistence._native_persistence_enabled() is False
    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    assert persistence._native_persistence_enabled() is False


def test_raven_persistence_settings_rejects_untrusted_site_or_namespace() -> None:
    settings = persistence.RavenPersistenceSettings(site=" raven.localhost ")
    assert settings.site == " raven.localhost "
    assert settings.namespace == persistence.RAVEN_PERSISTENCE_NAMESPACE

    with pytest.raises(ValueError, match="non-empty site"):
        persistence.RavenPersistenceSettings(site="   ")
    with pytest.raises(TypeError, match="namespace"):
        persistence.RavenPersistenceSettings(site="raven.localhost", namespace="not-a-uuid")  # type: ignore[arg-type]


def test_native_readiness_uses_one_mariadb_metadata_query_and_current_head(monkeypatch) -> None:
    session = _SchemaSession(
        columns=_native_columns(),
        revision=persistence._REQUIRED_NATIVE_SCHEMA_REVISION,
    )
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "true")

    persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()

    assert session.column_queries == 1
    assert session.revision_queries == 1
    assert "chats" not in persistence._REQUIRED_NATIVE_SCHEMA
    assert "messages" not in persistence._REQUIRED_NATIVE_SCHEMA
    assert persistence._REQUIRED_NATIVE_SCHEMA_REVISION == "20261003_pre_dispatch_retry"


def test_native_readiness_fails_closed_for_missing_owned_column_or_stale_head(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    columns = _native_columns()
    columns["rag_chat_jobs"].remove("source_revision")
    missing_column = _SchemaSession(
        columns=columns,
        revision=persistence._REQUIRED_NATIVE_SCHEMA_REVISION,
    )
    with pytest.raises(RuntimeError, match="required persistence columns are missing from rag_chat_jobs"):
        persistence.SQLAlchemyRavenChatCrud(lambda: missing_column).verify_schema()

    stale_head = _SchemaSession(columns=_native_columns(), revision="20260930_raven_native_refs")
    with pytest.raises(RuntimeError, match="required migration head"):
        persistence.SQLAlchemyRavenChatCrud(lambda: stale_head).verify_schema()
