"""Offline execution of both migration directions against recorded MariaDB DDL."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from scr.DB.models.assistant_v2 import Base

PATH = Path(__file__).resolve().parents[2] / 'alembic/versions/20261022_assistant_v2.py'


def load():
    spec = importlib.util.spec_from_file_location('v2_migration_test', PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recorder:
    def __init__(self, tables, *, pending=0):
        self.calls, self.ddl = [], []
        self.tables = tables
        self.pending = pending
        self.bind = sa.create_mock_engine('mysql+pymysql://', self.execute)
        self.bind.execute = self.execute
    def execute(self, statement, *args, **kwargs):
        self.ddl.append(str(statement.compile(dialect=mysql.dialect())))
        return SimpleNamespace(scalar_one=lambda: self.pending)
    def get_bind(self):
        return self.bind
    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


def test_upgrade_and_downgrade_create_fenced_tables_and_restore_retired_names(monkeypatch):
    module = load()
    recorder = Recorder(module.RETIRED)
    monkeypatch.setattr(module, 'op', recorder)
    monkeypatch.setattr(module.sa, 'inspect', lambda _: SimpleNamespace(get_table_names=lambda: list(recorder.tables)))
    module.upgrade()
    sql = '\n'.join(recorder.ddl)
    for name in module.NEW_TABLES:
        assert 'CREATE TABLE ' + name in sql
        assert set(module.Base.metadata.tables[name].columns.keys()) == set(Base.metadata.tables[name].columns.keys())
    assert 'FOREIGN KEY(site, job_id, source_revision, owner_pseudonym, channel_id)' in sql
    assert 'BINARY(12)' in sql and 'LONGBLOB' in sql and 'ascii_bin' in sql
    assert len([call for call in recorder.calls if call[0] == 'add_column']) == len(module.JOB_COLUMNS) + len(module.LIBRARY_COLUMNS)
    renames = [args for op, args, _ in recorder.calls if op == 'rename_table']
    assert set(renames) == {(name, 'retired_v1_' + name) for name in module.RETIRED}
    recorder.tables = ['retired_v1_' + name for name in module.RETIRED]
    recorder.calls.clear()
    module.downgrade()
    assert [args[0] for op, args, _ in recorder.calls if op == 'drop_table'] == list(reversed(module.NEW_TABLES))
    assert {(args[0], args[1]) for op, args, _ in recorder.calls if op == 'rename_table'} == {('retired_v1_' + name, name) for name in module.RETIRED}


def test_downgrade_refuses_before_any_mutation_if_v2_work_remains(monkeypatch):
    module = load()
    recorder = Recorder([], pending=1)
    monkeypatch.setattr(module, 'op', recorder)
    with pytest.raises(RuntimeError, match='assistant_v2_work_remains'):
        module.downgrade()
    assert recorder.calls == []


def test_migration_does_not_import_runtime_models_and_binding_fk_covers_all_columns():
    source = PATH.read_text()
    assert 'from scr.DB.models' not in source
    assert 'TIMESTAMPDIFF(MICROSECOND, issued_at, start_before) <= 1000000' in source
    assert '2592000000000' in source


def test_native_microsecond_revisions_use_bigint_and_downgrade_refuses_loss(monkeypatch):
    module = load()
    source = PATH.read_text()
    assert 'type_=sa.BigInteger()' in source
    assert dict(module.LIBRARY_COLUMNS)['v2_catalog_version'].__class__ is sa.BigInteger
    assert dict(module.LIBRARY_COLUMNS)['v2_generation'].__class__ is sa.BigInteger
    recorder = Recorder([])
    original = recorder.execute
    def execute(statement, *args, **kwargs):
        if 'source_revision > 2147483647' in str(statement):
            return SimpleNamespace(scalar_one=lambda: 1)
        return original(statement, *args, **kwargs)
    recorder.bind.execute = execute
    monkeypatch.setattr(module, 'op', recorder)
    with pytest.raises(RuntimeError, match='assistant_v2_revision_overflow'):
        module.downgrade()
    assert recorder.calls == []
