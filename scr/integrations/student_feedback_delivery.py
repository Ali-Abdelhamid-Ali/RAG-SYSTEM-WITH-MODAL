"""Bounded conversation feedback maintenance; never re-exports an answer trace."""
import asyncio
from contextlib import asynccontextmanager
import logging
from uuid import UUID
import anyio
from scr.DB.crud.student_feedback_events import claim_feedback,settle_feedback,eligible_feedback
from scr.trace_langsmith import StudentFeedbackRemoteConflict
from sqlalchemy import select
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.base import utc_now
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject

LOGGER=logging.getLogger('raven.student_feedback')

class StudentFeedbackDeliveryWorker:
    def __init__(self,session_factory,trace_settings,exporter,*,owner_reader=None,worker_barrier=None):
        self.sessions=session_factory;self.settings=trace_settings;self.exporter=exporter;self.owner_reader=owner_reader;self.barrier=worker_barrier
        if trace_settings.enabled and exporter is not None and (not callable(owner_reader) or worker_barrier is None):
            raise RuntimeError("feedback_owner_reader_required")
    def run_once(self):
        if not self.settings.enabled or self.exporter is None:return False
        scope=self.exporter.student_feedback_scope(self.settings)
        with self.sessions() as session:
            candidate=session.execute(select(StudentFeedbackEvent.id,RagChatJob.site,RagChatJob.owner_user_id,RagChatJob.owner_identity_epoch)
                .join(RagChatJob,RagChatJob.id==StudentFeedbackEvent.job_id)
                .where(*eligible_feedback(utc_now().replace(tzinfo=None)),
                    RagChatJob.owner_identity_epoch.is_not(None),
                    ~select(IdentityRetirementSubject.site).where(
                        IdentityRetirementSubject.site==RagChatJob.site,
                        IdentityRetirementSubject.owner_user_id==RagChatJob.owner_user_id,
                        IdentityRetirementSubject.active_reference.is_not(None)).exists())
                .order_by(StudentFeedbackEvent.created_at,StudentFeedbackEvent.id).limit(1)).first()
        if candidate is None:return False
        event_id,site,owner_id,epoch=candidate
        token=self.barrier.acquire_worker(site=site,owner_user_id=owner_id,identity_epoch=epoch)
        if token is None:return False
        try:
            with self.sessions() as session:
                with session.begin():
                    binding=session.execute(select(RagChatJob.site,RagChatJob.owner_user_id,RagChatJob.owner_identity_epoch)
                        .join(StudentFeedbackEvent,StudentFeedbackEvent.job_id==RagChatJob.id)
                        .where(StudentFeedbackEvent.id==event_id).with_for_update()).first()
                    if binding is None or tuple(binding)!=(site,owner_id,epoch):return False
                    event=claim_feedback(session,scope=scope,event_id=event_id)
            if event is None:return False
            delivered=False;conflict=False
            try:
                with self.sessions() as session:
                    owner=self.owner_reader(session,UUID(event['job_id']))
                    session.rollback()
                if owner != owner_id:
                    raise PermissionError("feedback owner binding changed")
                self.exporter.deliver_student_feedback(event,self.settings,owner_user_id=owner);delivered=True
            except (StudentFeedbackRemoteConflict,PermissionError):conflict=True
            except Exception:
                LOGGER.warning('student_feedback_delivery_unconfirmed')
            with self.sessions() as session:
                with session.begin():
                    return settle_feedback(session,event_id=event['id'],fence=event['fence'],delivered=delivered,conflict=conflict)
        finally:
            token.close()


@asynccontextmanager
async def running_student_feedback_delivery(session_factory,trace_settings,exporter,*,owner_reader=None,worker_barrier=None):
    if not trace_settings.enabled or exporter is None:
        yield;return
    worker=StudentFeedbackDeliveryWorker(session_factory,trace_settings,exporter,owner_reader=owner_reader,worker_barrier=worker_barrier);stop=asyncio.Event()
    async def run():
        while not stop.is_set():
            try:await anyio.to_thread.run_sync(worker.run_once)
            except Exception:LOGGER.warning('student_feedback_maintenance_unavailable')
            try:await asyncio.wait_for(stop.wait(),timeout=2)
            except TimeoutError:pass
    task=asyncio.create_task(run(),name='student-feedback-delivery')
    try:yield
    finally:
        stop.set();await task
