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


def test_the_mode_check_accepts_native_spellings_and_refuses_the_retired_mode(monkeypatch) -> None:
    """The variable can only confirm native mode now.

    ``_native_persistence_enabled`` used to map anything unrecognised --
    including ``false`` -- silently to the legacy projection's readiness
    contract.  Its replacement refuses instead of choosing.
    """

    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    persistence.require_native_persistence_mode()
    for value in ("1", "true", "TRUE", " yes ", "On"):
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", value)
        persistence.require_native_persistence_mode()
    for value in ("0", "false", " No ", "OFF"):
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", value)
        with pytest.raises(persistence.LegacyPersistenceModeRetired, match="retired"):
            persistence.require_native_persistence_mode()
    for value in ("", "enabled", "true \\nnot-really", "2"):
        monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", value)
        with pytest.raises(persistence.LegacyPersistenceModeRetired, match="must be true or unset"):
            persistence.require_native_persistence_mode()


def test_readiness_checks_the_native_contract_whatever_the_flag_says(monkeypatch) -> None:
    """``verify_schema`` no longer reads the environment at all."""

    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    session = _SchemaSession(columns=_native_columns(), revision="20261115_retire_completion")
    persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()
    assert (session.column_queries, session.revision_queries) == (1, 1)


def test_chat_id_derivation_is_unchanged_and_site_bound() -> None:
    """The chat UUID is a durable identifier; it must not move with the refactor."""

    import json
    from uuid import uuid5

    adapter = persistence.RavenPersistenceAdapter(
        settings=persistence.RavenPersistenceSettings(site="raven.localhost")
    )
    expected = uuid5(
        persistence.RAVEN_PERSISTENCE_NAMESPACE,
        json.dumps(["raven-chat-v1", "raven.localhost", "channel-a"], ensure_ascii=False, separators=(",", ":")),
    )
    assert adapter.site == "raven.localhost"
    assert adapter.chat_id_for_channel("channel-a") == expected
    other_site = persistence.RavenPersistenceAdapter(settings=persistence.RavenPersistenceSettings(site="other.localhost"))
    assert other_site.chat_id_for_channel("channel-a") != expected
    with pytest.raises(persistence.InvalidRavenTranscript):
        adapter.chat_id_for_channel("  ")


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
    assert persistence._REQUIRED_NATIVE_SCHEMA_REVISION == "20261115_retire_completion"
    assert persistence._COMPATIBLE_NATIVE_SCHEMA_REVISIONS == frozenset({"20261115_retire_completion"})
    assert "cited" in persistence._REQUIRED_NATIVE_SCHEMA["retrieval_results"]


@pytest.mark.parametrize(
    "revision",
    ["20261012_library_multicourse", "20261013_library_utc_default", "20261014_local_identity_boundary", "20261019_library_lms_sync_job", "20261109_owner_epoch", "unreviewed_future_head"],
)
def test_native_readiness_rejects_every_head_without_the_cited_column(monkeypatch, revision) -> None:
    """Only the exact reviewed complete schema head passes, never old/future heads."""
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    session = _SchemaSession(columns=_native_columns(), revision=revision)
    with pytest.raises(RuntimeError, match="required migration head"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


def test_native_readiness_requires_the_cited_column_at_the_current_head(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    columns = _native_columns()
    columns["retrieval_results"].discard("cited")
    session = _SchemaSession(columns=columns, revision=persistence._REQUIRED_NATIVE_SCHEMA_REVISION)
    with pytest.raises(RuntimeError, match="columns are missing from retrieval_results"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


def test_native_readiness_rejects_pre_decision_library_head(monkeypatch) -> None:
    session = _SchemaSession(columns=_native_columns(), revision="20261005_rag_library_core")
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    with pytest.raises(RuntimeError, match="required migration head"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


def test_native_readiness_rejects_pre_decision_selection_head(monkeypatch) -> None:
    session = _SchemaSession(columns=_native_columns(), revision="20261006_library_select")
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    with pytest.raises(RuntimeError, match="required migration head"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


def test_native_readiness_rejects_terminal_decision_head_without_span_migration(monkeypatch) -> None:
    session = _SchemaSession(columns=_native_columns(), revision="20261007_answer_decision")
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    with pytest.raises(RuntimeError, match="required migration head"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()
    assert session.column_queries == 1 and session.revision_queries == 1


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


@pytest.mark.parametrize("column", ["rag_library_pages_json", "rag_library_source_spans_json"])
def test_native_readiness_requires_span_columns_even_with_current_revision(monkeypatch, column):
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "1")
    columns = _native_columns()
    columns["retrieval_results"].discard(column)
    session = _SchemaSession(columns=columns, revision="20261011_library_spans")
    with pytest.raises(RuntimeError, match="columns are missing from retrieval_results"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


@pytest.mark.parametrize('table',['rag_student_feedback_events','rag_student_feedback_gate'])
def test_current_head_without_feedback_operational_table_is_not_ready(table):
    columns=_native_columns();columns.pop(table)
    session=_SchemaSession(columns=columns,revision='20261115_retire_completion')
    with pytest.raises(RuntimeError):persistence.SQLAlchemyRavenChatCrud(lambda:session).verify_schema()


@pytest.mark.parametrize("table", [
    "rag_identity_retirement_subjects", "rag_identity_retirement_operations", "rag_retirement_completions",
])
def test_current_head_without_identity_admission_table_is_not_ready(table):
    columns = _native_columns()
    columns.pop(table)
    session = _SchemaSession(columns=columns, revision="20261115_retire_completion")
    with pytest.raises(RuntimeError, match=f"required persistence table {table} is missing"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


@pytest.mark.parametrize(("table", "column"), [
    ("rag_identity_retirement_subjects", "active_reference"),
    ("rag_identity_retirement_operations", "identity_epoch"),
    ("rag_retirement_completions", "epoch_digest"),
    ("rag_retirement_completions", "trace_scope_digest"),
    ("rag_chat_jobs", "owner_identity_epoch"),
    ("user_memory_facts", "owner_identity_epoch"),
])
def test_current_head_without_identity_admission_column_is_not_ready(table, column):
    columns = _native_columns()
    columns[table].remove(column)
    session = _SchemaSession(columns=columns, revision="20261115_retire_completion")
    with pytest.raises(RuntimeError, match=f"required persistence columns are missing from {table}"):
        persistence.SQLAlchemyRavenChatCrud(lambda: session).verify_schema()


def test_identity_admission_review_covers_every_mapped_column():
    """ORM row loads select all mapped columns, including nullable evidence fields."""
    from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
    from scr.DB.models.retirement_completion import RetirementCompletion

    for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion):
        assert {column.name for column in model.__table__.columns} <= persistence._REQUIRED_NATIVE_SCHEMA[model.__tablename__]
    assert "owner_identity_epoch" in persistence._REQUIRED_NATIVE_SCHEMA["rag_chat_jobs"]
    assert "owner_identity_epoch" in persistence._REQUIRED_NATIVE_SCHEMA["user_memory_facts"]
