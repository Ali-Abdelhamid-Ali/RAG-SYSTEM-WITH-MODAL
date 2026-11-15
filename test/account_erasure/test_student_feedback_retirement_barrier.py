"""Feedback delivery shares the live account retirement fence."""
from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection
from types import SimpleNamespace
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from scr.DB.crud.answer_read_model import AnswerReadModel
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.integrations.student_feedback_delivery import StudentFeedbackDeliveryWorker
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from test.scr.DB.crud.test_student_feedback_events import feedback_engine, seed, write


def test_delivery_lease_drains_before_retirement_and_fenced_retry_never_sends(feedback_engine, tmp_path):
    factory = sessionmaker(feedback_engine)
    job, source = seed(feedback_engine)
    with factory.begin() as session:
        session.get(RagChatJob, job).owner_identity_epoch = 'a' * 64
        write(session, source, 'like')
    barrier = RetirementWorkerBarrier(str(tmp_path), factory)
    sent = []
    class Exporter:
        def student_feedback_scope(self, settings): return 'a'*64
        def deliver_student_feedback(self, event, settings, *, owner_user_id):
            sent.append(event['id'])
            with factory.begin() as session:
                start_retirement(session, reference='operation-123', site='synthetic.test',
                    owner_user_id=owner_user_id, identity_epoch='a'*64)
            assert barrier.acquire_retirement(reference='operation-123') is None
    worker = StudentFeedbackDeliveryWorker(factory, SimpleNamespace(enabled=True), Exporter(),
        owner_reader=lambda session, ident: AnswerReadModel(session).student_feedback_trace_owner(ident),
        worker_barrier=barrier, job_projection=SQLFeedbackJobProjection())
    assert worker.run_once()
    token = barrier.acquire_retirement(reference='operation-123')
    assert token is not None
    token.close()
    with factory.begin() as session:
        event = session.scalar(select(StudentFeedbackEvent))
        event.status = 'pending'; event.lease_expires_at = None
    assert worker.run_once() is False
    assert len(sent) == 1


def test_changed_owner_binding_never_reaches_exporter(feedback_engine, tmp_path):
    factory = sessionmaker(feedback_engine)
    job, source = seed(feedback_engine)
    with factory.begin() as session:
        session.get(RagChatJob, job).owner_identity_epoch = 'a' * 64
        write(session, source, 'like')
    sent = []
    class Exporter:
        def student_feedback_scope(self, settings): return 'a'*64
        def deliver_student_feedback(self, *args, **kwargs): sent.append(True)
    worker = StudentFeedbackDeliveryWorker(factory, SimpleNamespace(enabled=True), Exporter(),
        owner_reader=lambda session, ident: 'different@example.invalid',
        worker_barrier=RetirementWorkerBarrier(str(tmp_path), factory), job_projection=SQLFeedbackJobProjection())
    assert worker.run_once()
    assert not sent
    with factory() as session:
        assert session.scalar(select(StudentFeedbackEvent)).status == 'blocked'
