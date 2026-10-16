"""Use the actual owned 1118 recovery; never bypass cursor-loss refusal."""
from pathlib import Path
import importlib.util,types
import pytest
from alembic import op
from sqlalchemy.exc import OperationalError
from scr.DB.alembic_ownership import drop_column_reclaiming_row_size
ROOT=Path(__file__).resolve().parents[3]
@pytest.fixture
def revision(monkeypatch):
 s=importlib.util.spec_from_file_location('cursor_migration_row_size',ROOT/'alembic/versions/20261021_native_feedback_cursor.py');m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
 assert m.drop_column_reclaiming_row_size is drop_column_reclaiming_row_size
 calls=[]
 class Bind:
  cursor_count=0
  def scalar(self,query):calls.append('cursor_check');return self.cursor_count
  def execute(self,query):calls.append(str(query))
 bind=Bind();monkeypatch.setattr(m,'op',types.SimpleNamespace(get_context=lambda:types.SimpleNamespace(as_sql=False),get_bind=lambda:bind));return m,bind,calls

def error(code):return OperationalError('DROP',{},Exception(code,'Row size too large'if code==1118 else'other'))
def test_1118_rebuilds_once_then_retries_exact_column(revision,monkeypatch):
 m,bind,calls=revision;count=0
 def drop(table,column):
  nonlocal count
  calls.append(('drop',table,column));count+=1
  if count==1:raise error(1118)
 monkeypatch.setattr(op,'drop_column',drop);m.downgrade()
 assert calls==['cursor_check',('drop','rag_chat_jobs','native_feedback_source_digest'),'ALTER TABLE rag_chat_jobs FORCE',('drop','rag_chat_jobs','native_feedback_source_digest'),('drop','rag_chat_jobs','native_feedback_source_revision')]
def test_normal_drop_does_not_rebuild(revision,monkeypatch):
 m,bind,calls=revision;monkeypatch.setattr(op,'drop_column',lambda table,column:calls.append(('drop',table,column)));m.downgrade()
 assert calls==['cursor_check',('drop','rag_chat_jobs','native_feedback_source_digest'),('drop','rag_chat_jobs','native_feedback_source_revision')]
def test_other_database_error_propagates_no_rebuild(revision,monkeypatch):
 m,bind,calls=revision;e=error(1142)
 def deny(*args):calls.append('drop_denied');raise e
 monkeypatch.setattr(op,'drop_column',deny)
 with pytest.raises(OperationalError)as caught:m.downgrade()
 assert caught.value is e and calls==['cursor_check','drop_denied']
def test_nonempty_cursor_refusal_precedes_any_ddl(revision,monkeypatch):
 m,bind,calls=revision;bind.cursor_count=1;monkeypatch.setattr(op,'drop_column',lambda *args:pytest.fail('no drop'))
 with pytest.raises(RuntimeError,match='refuses_cursor_loss'):m.downgrade()
 assert calls==['cursor_check']
def test_offline_sql_refusal_has_no_cursor_query_or_ddl(revision,monkeypatch):
 m,bind,calls=revision;monkeypatch.setattr(m.op,'get_context',lambda:types.SimpleNamespace(as_sql=True))
 with pytest.raises(RuntimeError,match='requires_empty_cursor'):m.downgrade()
 assert calls==[]
def test_second_1118_propagates_without_loop(revision,monkeypatch):
 m,bind,calls=revision
 def fail(*args):calls.append('drop');raise error(1118)
 monkeypatch.setattr(op,'drop_column',fail)
 with pytest.raises(OperationalError):m.downgrade()
 assert calls==['cursor_check','drop','ALTER TABLE rag_chat_jobs FORCE','drop']
