"""Execute the online certificate against real models, never canned fence rows."""
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from infrastructure.production import dr
from scr.DB.models.library_v2 import Base, WriterSlotRow
from scr.DB.models.rag_library import RagLibraryJob
from test.tools.production.test_dr_online import online_env  # noqa: F401 -- local transport fixture
from tools.production import dr_backup


@pytest.fixture
def model_db():
    engine = create_engine('sqlite://', hide_parameters=True)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE rag_alembic_version (version_num TEXT)')
        connection.execute(text('INSERT INTO rag_alembic_version VALUES (:head)'), {'head': dr.SCHEMA_REVISION})
    with Session(engine) as session, session.begin():
        session.add(RagLibraryJob(job_key='a' * 64, kind='v2-catalog', state='pending'))
        session.add(WriterSlotRow(token='slot', site='test.invalid', scope_json={}, generation=1,
                                  state='completed', created_at=datetime(2026, 10, 21)))
    yield engine
    engine.dispose()


def sql_transport(engine, *, sqlite=False):
    """SQLite substitutes only MariaDB transaction/metadata syntax, not data SQL."""
    def query(_env, command, *, input):
        assert command == 'mariadb_query'
        with engine.connect() as connection:
            if sqlite and input == dr_backup.WATERMARK_SCHEMA_SQL:
                inspector = inspect(connection)
                rows = [(table, column['name']) for table in inspector.get_table_names()
                        for column in inspector.get_columns(table)]
            else:
                rows = []
                for statement in input.decode().split(';'):
                    statement = statement.strip()
                    if not statement:
                        continue
                    if sqlite and not statement.startswith('SELECT'):
                        continue
                    if sqlite and 'FROM information_schema.tables' in statement:
                        rows.append(('engine', 'rag_writer_slots', 'InnoDB'))
                    else:
                        result = connection.exec_driver_sql(statement)
                        if result.returns_rows:
                            rows.extend(result.fetchall())
        return ('\n'.join('\t'.join('NULL' if v is None else str(v) for v in row) for row in rows) + '\n').encode()
    return query


def test_exact_watermark_selects_execute_against_current_models(model_db, monkeypatch):
    monkeypatch.setattr(dr_backup, 'helper', sql_transport(model_db, sqlite=True))
    assert 'updated_at' not in RagLibraryJob.__table__.columns
    assert len(dr_backup.watermark({})) == 64
    # Every projected and ordering column is part of the model/current head.
    for table, columns, order in dr_backup.WATERMARK_ROWS.values():
        actual = {column['name'] for column in inspect(model_db).get_columns(table)}
        assert set(columns) | set(order) <= actual
    assert not {'v2_bytes', 'v2_catalog_json', 'lms_sync_targets', 'failure_code'} & set(dr_backup.WATERMARK_ROWS['job'][1])


@pytest.mark.parametrize('column,value', [
    ('lease_fence', 1), ('attempts', 1), ('state', 'failed'),
    ('lease_expires_at', datetime(2026, 10, 21)), ('available_at', datetime(2026, 10, 22)),
    ('completed_at', datetime(2026, 10, 22)), ('v2_generation', 2), ('v2_catalog_version', 3),
    ('v2_digest', 'b' * 64), ('v2_expires_at', datetime(2026, 10, 23)),
])
def test_job_mutation_changes_certificate_without_updated_at(model_db, monkeypatch, column, value):
    monkeypatch.setattr(dr_backup, 'helper', sql_transport(model_db, sqlite=True))
    before = dr_backup.watermark({})
    with model_db.begin() as connection:
        connection.execute(RagLibraryJob.__table__.update().values({column: value}))
    assert dr_backup.watermark({}) != before


@pytest.mark.parametrize('state', ['extracting', 'indexing'])
def test_real_active_jobs_refuse_capture(model_db, monkeypatch, state):
    monkeypatch.setattr(dr_backup, 'helper', sql_transport(model_db, sqlite=True))
    with model_db.begin() as connection:
        connection.execute(RagLibraryJob.__table__.update().values(state=state))
    with pytest.raises(dr_backup.CaptureChanged, match='online_writers_busy'):
        dr_backup.watermark({})


def test_missing_required_column_refuses_before_fence_query(model_db, monkeypatch):
    with model_db.begin() as connection:
        connection.exec_driver_sql('ALTER TABLE rag_library_jobs DROP COLUMN lease_fence')
    actual = sql_transport(model_db, sqlite=True)
    def metadata_only(env, command, *, input):
        assert input == dr_backup.WATERMARK_SCHEMA_SQL, 'must refuse before selecting an absent column'
        return actual(env, command, input=input)
    monkeypatch.setattr(dr_backup, 'helper', metadata_only)
    with pytest.raises(dr.Refused, match=r'online_schema_incompatible: missing rag_library_jobs.lease_fence; keep the daily fallback'):
        dr_backup.watermark({})


@pytest.mark.non_rag_mariadb
def test_watermark_against_actual_migration_head(migrated_native_schema, monkeypatch):
    """The guarded fixture applies real Alembic migrations to disposable MariaDB."""
    engine = migrated_native_schema
    monkeypatch.setattr(dr_backup, 'helper', sql_transport(engine))
    now = datetime(2026, 10, 21)
    with engine.begin() as connection:
        connection.execute(RagLibraryJob.__table__.insert().values(job_key='c' * 64, kind='v2-catalog', state='pending', available_at=now))
    before = dr_backup.watermark({})
    with engine.begin() as connection:
        connection.execute(RagLibraryJob.__table__.update().values(lease_fence=1, attempts=1, available_at=now + timedelta(seconds=1)))
    assert dr_backup.watermark({}) != before


def test_job_change_during_capture_discards_whole_attempt(model_db, online_env, monkeypatch):  # noqa: F811
    # Use real model queries for fences while existing fake Docker transports
    # the dump/files. A canned SQL response cannot hide this schema regression.
    actual_helper = dr_backup.helper
    queries = sql_transport(model_db, sqlite=True)
    def helper(env, command, *args, **kwargs):
        if command == 'mariadb_query':
            return queries(env, command, **kwargs)
        return actual_helper(env, command, *args, **kwargs)
    monkeypatch.setattr(dr_backup, 'helper', helper)
    actual_snapshot = dr_backup.snapshot_collections
    def snapshot(env, backup):
        result = actual_snapshot(env, backup)
        with model_db.begin() as connection:
            connection.execute(RagLibraryJob.__table__.update().values(lease_fence=1, attempts=1))
        return result
    monkeypatch.setattr(dr_backup, 'snapshot_collections', snapshot)
    with pytest.raises(dr_backup.CaptureChanged, match='online_fence_changed'):
        dr_backup.online_backup(min_free_mb=0, attempts=1)
    assert not [p for p in Path(online_env['RAG_BACKUP_DIR']).iterdir() if not p.name.startswith('.')]
    assert not list(Path(online_env['RAG_DR_SCRATCH_DIR']).iterdir())
    assert (Path(online_env['RAG_DR_STATE_DIR']) / 'readers-ready.json').read_text() == 'LIVE-READINESS-MUST-SURVIVE'
