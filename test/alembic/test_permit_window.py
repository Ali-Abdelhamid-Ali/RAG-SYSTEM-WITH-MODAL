"""Permit schema round trips, SQL boundaries, and fail-closed serving."""
import importlib.util
import io
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable

from contracts.assistant_v2.models import OPERATION_PERMIT_TTL_MS, RUNNER_PERMIT_TTL_MS
from infrastructure.production import dr
from scr.DB.models.assistant_v2 import Permit
from scr.DB.models.base import UTC_DATETIME
from scr.DB.models.permit_window import PERMIT_SCHEMA_REVISION, PERMIT_WINDOW_CHECK, permit_window_sql, validate_permit_schema
from scr.main import SCHEMA_REVISION
from scr.permits.service import PermitService

ROOT = Path(__file__).resolve().parents[2]


def migration():
    spec = importlib.util.spec_from_file_location('permit_window_revision', ROOT / 'alembic/versions/20261023_permit_window.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ledger(connection, *, temporary=False):
    metadata = sa.MetaData()
    table = sa.Table('rag_stage_permits', metadata,
        sa.Column('permit_id', sa.Integer, primary_key=True), sa.Column('stage', sa.String(24), nullable=False),
        sa.Column('issued_at', UTC_DATETIME, nullable=False), sa.Column('start_before', UTC_DATETIME, nullable=False),
        sa.Column('consumed_at', sa.DateTime),
        sa.CheckConstraint('start_before > issued_at', name='v2_permit_positive_window'),
        sa.CheckConstraint(permit_window_sql(connection.dialect.name, legacy=True), name=PERMIT_WINDOW_CHECK),
        sa.UniqueConstraint('stage', 'issued_at', name='unique_test_binding'),
        prefixes=['TEMPORARY'] if temporary else [])
    metadata.create_all(connection, checkfirst=False)
    return table


def insert(connection, table, *, stage, window_us, key=1):
    issued = datetime(2026, 10, 23, 0, 0, 0, 999999) + timedelta(seconds=key)
    connection.execute(table.insert().values(permit_id=key, stage=stage, issued_at=issued,
        start_before=issued + timedelta(microseconds=window_us)))


def test_sqlite_upgrade_downgrade_preserves_rows_and_other_checks():
    engine = sa.create_engine('sqlite://')
    module = migration()
    with engine.begin() as connection:
        table = ledger(connection)
        insert(connection, table, stage='scope', window_us=1_000_000)
        module.op = Operations(MigrationContext.configure(connection))
        with pytest.raises(RuntimeError, match='schema_runner_window=1000ms required_runner_window=30000ms'):
            validate_permit_schema(connection)
        module.upgrade()
        validate_permit_schema(connection)
        assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 1
        module.downgrade()
        assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 1
        with pytest.raises(sa.exc.IntegrityError):
            insert(connection, table, stage='text-rerank', window_us=30_000_000, key=2)
        assert {c['name'] for c in sa.inspect(connection).get_check_constraints(table.name)} == {
            PERMIT_WINDOW_CHECK, 'v2_permit_positive_window'}
        assert sa.inspect(connection).get_unique_constraints(table.name)[0]['name'] == 'unique_test_binding'
    engine.dispose()


@pytest.mark.parametrize('stage,limit', [('scope', 30_000_000), ('text-rerank', 30_000_000),
    ('generation', 1_000_000), ('delivery', 1_000_000), ('view', 1_000_000)])
def test_per_stage_exact_microsecond_boundaries(stage, limit):
    engine = sa.create_engine('sqlite://')
    module = migration()
    with engine.begin() as connection:
        table = ledger(connection)
        module.op = Operations(MigrationContext.configure(connection))
        module.upgrade()
        insert(connection, table, stage=stage, window_us=limit)
        for window in (0, -1, limit + 1):
            with pytest.raises(sa.exc.IntegrityError):
                insert(connection, table, stage=stage, window_us=window, key=2)
        if limit > 1_000_000:
            connection.execute(table.update().values(consumed_at=datetime(2026, 10, 23, 1)))
            with pytest.raises(RuntimeError, match='permit_window_downgrade_blocked'):
                module.downgrade()
            validate_permit_schema(connection)
            assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 1
    engine.dispose()


@pytest.mark.parametrize('dialect', [mysql.dialect(), postgresql.dialect()])
def test_online_compatible_ddl_and_model_match_contract(dialect):
    output = io.StringIO()
    module = migration()
    module.op = Operations(MigrationContext.configure(dialect=dialect, opts={'as_sql': True, 'output_buffer': output}))
    module.upgrade()
    sql = output.getvalue()
    assert f'CHECK ({permit_window_sql(dialect.name)})' in sql
    assert 'DROP CONSTRAINT v2_permit_max_window' in sql
    assert '30000000' in sql and '1000000' in sql
    if dialect.name == 'mysql':
        assert sql.count('ALTER TABLE') == 1
    output.truncate(0)
    output.seek(0)
    module.op.get_bind = lambda: SimpleNamespace(dialect=dialect, execute=lambda _: SimpleNamespace(scalar_one=lambda: 0))
    module.downgrade()
    assert f'CHECK ({permit_window_sql(dialect.name, legacy=True)})' in output.getvalue()
    model_sql = str(CreateTable(Permit.__table__).compile(dialect=dialect))
    assert f'CHECK ({permit_window_sql(dialect.name)})' in model_sql
    assert (RUNNER_PERMIT_TTL_MS, OPERATION_PERMIT_TTL_MS) == (30_000, 1_000)
    assert module.revision == SCHEMA_REVISION == dr.SCHEMA_REVISION == PERMIT_SCHEMA_REVISION


def test_metadata_sqlite_uses_identical_constraint():
    assert permit_window_sql('sqlite') in str(CreateTable(Permit.__table__).compile(dialect=sqlite.dialect()))


def test_permit_consumer_refuses_legacy_or_missing_schema_at_construction():
    engine = sa.create_engine('sqlite://')
    sessions = sessionmaker(engine)
    with pytest.raises(RuntimeError, match='permit_window_schema_unreadable'):
        PermitService(sessions)
    with engine.begin() as connection:
        ledger(connection)
    with pytest.raises(RuntimeError, match='schema_runner_window=1000ms'):
        PermitService(sessions)
    engine.dispose()


def test_unknown_or_overbroad_check_never_satisfies_startup(monkeypatch):
    from scr.DB.models import permit_window as permit_schema
    engine = sa.create_engine('sqlite://')
    for sql in ('', '1=1', permit_window_sql('sqlite') + ' OR 1=1'):
        inspector = SimpleNamespace(get_check_constraints=lambda _table, clause=sql: [{'name': PERMIT_WINDOW_CHECK, 'sqltext': clause}])
        monkeypatch.setattr(permit_schema, 'inspect', lambda _, result=inspector: result)
        with engine.connect() as connection, pytest.raises(RuntimeError, match='missing_or_unrecognized'):
            validate_permit_schema(connection)
    engine.dispose()


def test_contract_drift_is_refused_at_import(monkeypatch):
    import contracts.assistant_v2.models as models
    monkeypatch.setattr(models, 'RUNNER_PERMIT_TTL_MS', 31_000)
    spec = importlib.util.spec_from_file_location('drifted_permit_schema', ROOT / 'scr/DB/models/permit_window.py')
    with pytest.raises(RuntimeError, match='permit_window_contract_changed'):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


def test_disposable_mariadb_upgrade_downgrade_and_stage_limits(synthetic_mariadb_engine):
    module = migration()
    with synthetic_mariadb_engine.begin() as connection:
        # Shadow any migrated ledger on this one disposable connection. The
        # test never drops or changes the permanent table, regardless of order.
        table = ledger(connection, temporary=True)
        module.op = Operations(MigrationContext.configure(connection))
        try:
            module.upgrade()
            validate_permit_schema(connection)
            for key, stage in enumerate(('scope', 'text-rerank', 'generation', 'delivery', 'view'), 1):
                limit = 30_000_000 if key < 3 else 1_000_000
                insert(connection, table, stage=stage, window_us=limit, key=key)
                with pytest.raises(sa.exc.DBAPIError, match='v2_permit_max_window'):
                    insert(connection, table, stage=stage, window_us=limit + 1, key=key + 10)
            with pytest.raises(RuntimeError, match='permit_window_downgrade_blocked'):
                module.downgrade()
            validate_permit_schema(connection)
            # Only this disposable test's rows are removed; never migration code.
            connection.execute(table.delete().where(table.c.stage.in_(('scope', 'text-rerank'))))
            module.downgrade()
            with pytest.raises(sa.exc.DBAPIError, match='v2_permit_max_window'):
                insert(connection, table, stage='scope', window_us=30_000_000, key=30)
            assert connection.scalar(sa.select(sa.func.count()).select_from(table)) == 3
            module.upgrade()
            validate_permit_schema(connection)
        finally:
            table.drop(connection)
