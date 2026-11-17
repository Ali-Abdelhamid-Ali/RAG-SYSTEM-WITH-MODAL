"""Joined feedback read and locked identity recheck remain one projection."""
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from types import SimpleNamespace
from sqlalchemy import event, select
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import sessionmaker
import pytest
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection
from scr.integrations.student_feedback_delivery import StudentFeedbackDeliveryWorker
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from test.scr.DB.crud.test_student_feedback_events import feedback_engine, seed, write


def test_actual_projection_uses_joined_eligibility_and_locked_recheck(feedback_engine):
    job, source = seed(feedback_engine)
    factory = sessionmaker(feedback_engine)
    with factory.begin() as session: write(session, source, 'like')
    seen = []
    @event.listens_for(feedback_engine, 'before_cursor_execute')
    def capture(_conn, _cursor, statement, _params, _context, _many):
        if 'SELECT' in statement.upper(): seen.append(statement)
    projection = SQLFeedbackJobProjection()
    with factory.begin() as session:
        candidate = projection.candidate(session, now=datetime(2030, 1, 1))
        assert candidate is not None
        assert projection.lock_binding(session, event_id=candidate.event_id) == candidate
    assert all('JOIN' in query.upper() and 'rag_chat_jobs' in query and 'student_feedback' in query for query in seen[-2:])
    sql = str(projection.candidate_statement(datetime(2030, 1, 1)).compile(dialect=mysql.dialect())).upper().replace('`', '')
    assert all(token in sql for token in ('ORDER BY', 'LIMIT', 'NOT (EXISTS', 'OWNER_IDENTITY_EPOCH IS NOT NULL'))
    assert str(projection.lock_statement(candidate.event_id).compile(dialect=mysql.dialect())).upper().endswith('FOR UPDATE')
    with pytest.raises(FrozenInstanceError): candidate.owner_user_id = 'different'


def test_binding_changed_after_lock_never_claims_or_exports(feedback_engine, tmp_path):
    _, source = seed(feedback_engine)
    factory = sessionmaker(feedback_engine)
    with factory.begin() as session: write(session, source, 'like')
    actual = SQLFeedbackJobProjection()
    class ChangedProjection:
        def candidate(self, session, *, now): return actual.candidate(session, now=now)
        def lock_binding(self, session, *, event_id):
            return replace(actual.lock_binding(session, event_id=event_id), identity_epoch='b' * 64)
    sent = []
    class Exporter:
        def student_feedback_scope(self, settings): return 'a' * 64
        def deliver_student_feedback(self, *args, **kwargs): sent.append(True)
    worker = StudentFeedbackDeliveryWorker(factory, SimpleNamespace(enabled=True), Exporter(),
        owner_reader=lambda *_: 'student', worker_barrier=RetirementWorkerBarrier(str(tmp_path), factory),
        job_projection=ChangedProjection())
    assert worker.run_once() is False and not sent
    with factory() as session:
        event_row = session.scalar(select(StudentFeedbackEvent))
        assert (event_row.status, event_row.attempts) == ('pending', 0)


def test_missing_projection_rejected_before_sql():
    calls = []
    with pytest.raises(RuntimeError, match='feedback_owner_reader_required'):
        StudentFeedbackDeliveryWorker(lambda: calls.append(True), SimpleNamespace(enabled=True), object(),
            owner_reader=lambda *_: 'student', worker_barrier=object())
    assert calls == []
