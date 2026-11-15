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

    def test_trace_inventory_locks_owner_candidates_and_excludes_other_scopes(self):
        from datetime import datetime
        from uuid import UUID
        from dataclasses import asdict
        owner = self.owner
        entries = ((owner, 'site', self.epoch), (owner, 'other', self.epoch),
                   (owner, 'site', 'b'*64), (owner, 'site', None), (owner.upper(), 'site', self.epoch))
        with self.factory.begin() as session:
            for index, (who, site, epoch) in enumerate(entries, 1):
                ident = UUID(int=index)
                session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=who,
                    owner_identity_epoch=epoch, site=site, channel_id='c', question_message_id='q',
                    traceparent='trace', accepted_at=datetime(2026, 1, 2, 3, 4, 5)))
        @event.listens_for(self.engine, 'before_cursor_execute', retval=True)
        def casefold(_conn, _cursor, sql, params, _context, _many):
            return sql.replace('rag_chat_jobs.owner_user_id = ?',
                               'rag_chat_jobs.owner_user_id = ? COLLATE NOCASE'), params
        try:
            with self.factory() as session:
                statements = []
                @event.listens_for(session, 'do_orm_execute')
                def capture(state): statements.append(state.statement)
                snapshot = RetirementJobData().trace_inventory_rows(session,
                    RetirementBinding('operation-123', 'site', owner, self.epoch))
                assert len(statements) == 1 and statements[0]._for_update_arg is not None
                assert set(snapshot.excluded_job_ids) == {str(UUID(int=i)) for i in (2, 3, 4)}
                assert [asdict(row) for row in snapshot.answer_jobs] == [dict(job_id=str(UUID(int=1)),
                    kind='answer', channel_id='c', traceparent='trace', accepted_at='2026-01-02 03:04:05')]
                with pytest.raises(FrozenInstanceError): snapshot.answer_jobs[0].kind = 'changed'
                session.rollback()
        finally:
            event.remove(self.engine, 'before_cursor_execute', casefold)


def test_missing_job_trace_projection_is_rejected_before_database():
    from types import SimpleNamespace
    from scr.shared.retirement_contract import RetirementOperationConflict
    from scr.stores.access.retirement_trace_inventory import capture_trace_inventory
    provider = SimpleNamespace(current_jobs=lambda *_: (), unbound_jobs=lambda *_: (),
                               origin=lambda *_: None, bind_unbound=lambda *_: None)
    def no_session(): raise AssertionError('database opened')
    with pytest.raises(RetirementOperationConflict, match='job provider unavailable'):
        capture_trace_inventory(no_session, reference='operation-123', barrier_token=None,
                                ledger_root='', job_data=provider, library_data=None)
