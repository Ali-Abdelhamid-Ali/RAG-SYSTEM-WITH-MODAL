"""Applied history untouched; new outbox schema is owned and loss-averse."""
import importlib.util
from pathlib import Path
import pytest
from sqlalchemy import create_engine,MetaData,Table,Column,String,insert
from types import SimpleNamespace


def migration():
    p=Path(__file__).resolve().parents[2]/'alembic/versions/20261020_student_feedback_events.py'
    spec=importlib.util.spec_from_file_location('student_feedback_revision',p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def test_revision_has_exact_current_parent_and_owned_job_fk_only(monkeypatch):
    m=migration();assert m.down_revision=='20261019_browser_sessions'
    tables=[];indexes=[]
    monkeypatch.setattr(m,'op',SimpleNamespace(create_table=lambda *a,**k:tables.append((a,k)),create_index=lambda *a,**k:indexes.append(a),bulk_insert=lambda *a:None))
    m.upgrade();args,_=tables[1]
    assert args[0]=='rag_student_feedback_events'
    foreign=[fk.target_fullname for col in args[1:]if isinstance(col,Column)for fk in col.foreign_keys]
    assert foreign==['rag_chat_jobs.id']
    assert all('owner'not in col.name and'detail'not in col.name for col in args[1:]if isinstance(col,Column))
    assert indexes[0][0]=='ix_rag_student_feedback_due'


def test_downgrade_refuses_nonempty_and_offline_instead_of_dropping(monkeypatch):
    m=migration();engine=create_engine('sqlite://');meta=MetaData();table=Table(m.TABLE,meta,Column('id',String,primary_key=True));meta.create_all(engine)
    with engine.begin()as c:c.execute(insert(table).values(id='synthetic'))
    dropped=[]
    with engine.connect()as c:
        monkeypatch.setattr(m,'op',SimpleNamespace(get_context=lambda:SimpleNamespace(as_sql=False),get_bind=lambda:c,drop_table=lambda name:dropped.append(name)))
        with pytest.raises(RuntimeError,match='refuses_state_loss'):m.downgrade()
    assert dropped==[]
    monkeypatch.setattr(m,'op',SimpleNamespace(get_context=lambda:SimpleNamespace(as_sql=True)))
    with pytest.raises(RuntimeError,match='requires_empty_queue'):m.downgrade()
