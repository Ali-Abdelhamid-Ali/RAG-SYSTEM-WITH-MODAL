"""Binding updates the already-locked job instance and remains transactional."""
from dataclasses import FrozenInstanceError
from uuid import uuid4
from sqlalchemy import event
import pytest
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_erasure_ports import RetirementBinding


class TestLockedJobData(SyntheticSQLFinalizerFixture):
    def test_immutable_view_and_no_read_before_bind_then_rollback(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='site', channel_id='c', question_message_id='q'))
        binding = RetirementBinding('operation-123', 'site', self.owner, self.epoch)
        provider = RetirementJobData()
        with self.factory() as session:
            jobs = provider.unbound_jobs(session, binding)
            with pytest.raises(FrozenInstanceError): jobs[0].site = 'different'
            statements = []
            @event.listens_for(session.bind, 'before_cursor_execute')
            def capture(_conn, _cursor, sql, _params, _ctx, _many): statements.append(sql)
            try:
                provider.bind_unbound(session, binding, jobs)
            finally:
                event.remove(session.bind, 'before_cursor_execute', capture)
            assert not any(sql.lstrip().upper().startswith('SELECT') for sql in statements)
            session.rollback()
        with self.factory() as session:
            assert session.get(RagChatJob, ident).owner_identity_epoch is None

    def test_tokens_cannot_escape_session_or_transaction(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='site', channel_id='c', question_message_id='q'))
        binding = RetirementBinding('operation-123', 'site', self.owner, self.epoch)
        provider = RetirementJobData()
        with self.factory() as first, self.factory() as other:
            jobs = provider.unbound_jobs(first, binding)
            assert not hasattr(jobs[0], '_locked_row')
            assert all(not isinstance(getattr(jobs[0], name), RagChatJob) for name in jobs[0].__slots__)
            from scr.shared.retirement_contract import RetirementOperationConflict
            with pytest.raises(RetirementOperationConflict): provider.bind_unbound(other, binding, jobs)
            first.rollback()
            assert 'retirement_locked_jobs' not in first.info
            first.begin()
            with pytest.raises(RetirementOperationConflict): provider.bind_unbound(first, binding, jobs)
            first.rollback()
        with self.factory() as session:
            assert session.get(RagChatJob, ident).owner_identity_epoch is None

    def test_nested_tokens_expire_and_parent_token_resumes_without_read(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='site', channel_id='c', question_message_id='q'))
        binding = RetirementBinding('operation-123', 'site', self.owner, self.epoch)
        provider = RetirementJobData()
        from scr.shared.retirement_contract import RetirementOperationConflict
        with self.factory() as session:
            parent = provider.unbound_jobs(session, binding)
            nested_tx = session.begin_nested()
            nested = provider.unbound_jobs(session, binding)
            with pytest.raises(RetirementOperationConflict):
                provider.bind_unbound(session, binding, parent)
            nested_tx.rollback()
            with pytest.raises(RetirementOperationConflict):
                provider.bind_unbound(session, binding, nested)
            statements = []
            @event.listens_for(session.bind, 'before_cursor_execute')
            def capture(_conn, _cursor, sql, _params, _ctx, _many): statements.append(sql)
            try:
                provider.bind_unbound(session, binding, parent)
            finally:
                event.remove(session.bind, 'before_cursor_execute', capture)
            assert not any(sql.lstrip().upper().startswith('SELECT') for sql in statements)
            session.rollback()
            assert 'retirement_locked_jobs' not in session.info
        with self.factory() as session:
            assert session.get(RagChatJob, ident).owner_identity_epoch is None
