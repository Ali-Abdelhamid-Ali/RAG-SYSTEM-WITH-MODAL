from __future__ import annotations

from pathlib import Path

import pytest

from scr.DB.config import DatabaseConfigurationError, DatabaseSettings
from scr.DB.migration import ACTIVE_OWNED_TABLES, BROWSER_AUTH_OWNED_TABLES, HISTORICAL_OWNED_TABLES, LIBRARY_OWNED_TABLES, owned_table_name


ROOT = Path(__file__).resolve().parents[3]


def test_active_database_scope_has_only_retained_native_tables() -> None:
    assert ACTIVE_OWNED_TABLES == {
        "rag_chat_jobs",
        "user_memory_facts",
        "message_feedback",
        "retrieval_results",
        *LIBRARY_OWNED_TABLES, *BROWSER_AUTH_OWNED_TABLES,
        "rag_student_feedback_events", "rag_student_feedback_gate",
        "rag_raven_inbox_cursors", "rag_mobile_assistant_turns",
    }
    assert {"chats", "messages"} <= HISTORICAL_OWNED_TABLES
    assert {"chats", "messages"}.isdisjoint(ACTIVE_OWNED_TABLES)


def test_migrations_reject_non_rag_table_names() -> None:
    with pytest.raises(RuntimeError, match="do not own table"):
        owned_table_name("tabUser")


def test_database_configuration_requires_mariadb_and_has_no_sensitive_echo() -> None:
    with pytest.raises(DatabaseConfigurationError, match=r"mysql\+pymysql"):
        DatabaseSettings("postgresql://student:secret@example.invalid/chat")
    with pytest.raises(DatabaseConfigurationError) as failure:
        DatabaseSettings("mysql+pymysql://student:secret@example.invalid")
    assert "secret" not in str(failure.value)


def test_native_readiness_contract_mentions_source_revision_correlation_and_current_head() -> None:
    source = (ROOT / "scr/integrations/raven_persistence.py").read_text(encoding="utf-8")
    assert '"source_revision"' in source
    assert '"request_id", "trace_id", "traceparent"' in source
    # The worker persists terminal decision metadata for every native answer,
    # so readiness fails closed until that project-owned column is available.
    assert '"answer_decision_json"' in source
    assert '_REQUIRED_NATIVE_SCHEMA_REVISION = CURRENT_SCHEMA_REVISION' in source
    assert '"rag_library_pages_json", "rag_library_source_spans_json", "cited"' in source


def test_source_revision_migration_follows_native_refs() -> None:
    source = (ROOT / "alembic/versions/20261001_raven_source_revision.py").read_text(encoding="utf-8")
    assert 'down_revision = "20260930_raven_native_refs"' in source
    assert '"source_revision"' in source
    assert '"raven_source_revision"' in source


def test_reply_lookup_index_model_and_reversible_migration():
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace
    from scr.DB.models.rag_chat_job import RagChatJob

    name = 'ix_rag_chat_jobs_owner_channel_reply'
    index = next(index for index in RagChatJob.__table__.indexes if index.name == name)
    assert [column.name for column in index.columns] == [
        'owner_user_id', 'site', 'channel_id', 'raven_reply_message_id'
    ]
    spec = importlib.util.spec_from_file_location('reply_lookup_revision', Path(__file__).resolve().parents[3] / 'alembic/versions/20261125_reply_lookup_index.py')
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    assert revision.down_revision == '20261109_owner_epoch'
    calls = []
    original = revision.op
    try:
        revision.op = SimpleNamespace(
            create_index=lambda *args, **kwargs: calls.append(('create', args, kwargs)),
            drop_index=lambda *args, **kwargs: calls.append(('drop', args, kwargs)),
        )
        revision.upgrade()
        revision.downgrade()
    finally:
        revision.op = original
    assert calls[0][0] == 'create' and calls[0][1][0] == name
    assert calls[1][0] == 'drop' and calls[1][1][0] == name


@pytest.mark.non_rag_mariadb
def test_reply_index_upgrade_and_downgrade_on_mariadb(migrated_native_schema, monkeypatch):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    spec = importlib.util.spec_from_file_location('reply_lookup_mariadb_revision', Path(__file__).resolve().parents[3] / 'alembic/versions/20261125_reply_lookup_index.py')
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    with migrated_native_schema.connect() as connection:
        monkeypatch.setattr(revision, 'op', Operations(MigrationContext.configure(connection)))
        assert revision.INDEX in {item['name'] for item in inspect(connection).get_indexes('rag_chat_jobs')}
        revision.downgrade()
        assert revision.INDEX not in {item['name'] for item in inspect(connection).get_indexes('rag_chat_jobs')}
        revision.upgrade()
        assert revision.INDEX in {item['name'] for item in inspect(connection).get_indexes('rag_chat_jobs')}


@pytest.mark.non_rag_mariadb
def test_summary_frontier_upgrade_and_downgrade_on_mariadb(migrated_native_schema, monkeypatch):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect

    spec = importlib.util.spec_from_file_location('summary_frontier_mariadb_revision', Path(__file__).resolve().parents[3] / 'alembic/versions/20261125_summary_frontier.py')
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    columns = {'summary_frontier_question_id', 'summary_frontier_revision', 'summary_frontier_question'}
    with migrated_native_schema.connect() as connection:
        monkeypatch.setattr(revision, 'op', Operations(MigrationContext.configure(connection)))
        assert columns <= {item['name'] for item in inspect(connection).get_columns('rag_chat_jobs')}
        monkeypatch.setattr('alembic.op.drop_column', revision.op.drop_column)
        revision.downgrade()
        assert columns.isdisjoint({item['name'] for item in inspect(connection).get_columns('rag_chat_jobs')})
        revision.upgrade()
        assert columns <= {item['name'] for item in inspect(connection).get_columns('rag_chat_jobs')}


def test_delivery_scan_and_summary_frontier_use_off_page_text():
    from sqlalchemy import Text
    from scr.DB.models.raven_inbox_cursor import RavenInboxCursor
    from scr.DB.models.rag_chat_job import RagChatJob

    assert isinstance(RavenInboxCursor.__table__.c.scan_json.type, Text)
    assert isinstance(RagChatJob.__table__.c.summary_frontier_question_id.type, Text)


@pytest.mark.non_rag_mariadb
def test_summary_frontier_downgrade_reclaims_exhausted_instant_slots(migrated_native_schema, monkeypatch):
    from importlib.util import spec_from_file_location, module_from_spec
    from types import SimpleNamespace
    from sqlalchemy.exc import OperationalError

    spec = spec_from_file_location('summary_frontier_revision', ROOT / 'alembic/versions/20261125_summary_frontier.py')
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    engine = migrated_native_schema
    calls = []
    with engine.connect() as connection:
        def drop(table, column):
            calls.append(column)
            if len(calls) == 1:
                raise OperationalError('synthetic instant drop', {}, Exception(1118, 'Row size too large'))
        # Exercise real MariaDB FORCE while keeping the fixture schema intact.
        monkeypatch.setattr(revision, 'op', SimpleNamespace(get_bind=lambda: connection, drop_column=drop))
        monkeypatch.setattr('alembic.op.drop_column', drop)
        revision.downgrade()
    assert calls == ['summary_frontier_question', 'summary_frontier_question',
                     'summary_frontier_revision', 'summary_frontier_question_id']
