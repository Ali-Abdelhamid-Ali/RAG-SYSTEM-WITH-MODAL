"""Bounded conversation feedback maintenance; never re-exports an answer trace."""
import asyncio
from contextlib import asynccontextmanager
import logging
from uuid import UUID
import anyio
from scr.DB.crud.student_feedback_events import claim_feedback,settle_feedback
from scr.trace_langsmith import StudentFeedbackRemoteConflict

LOGGER=logging.getLogger('raven.student_feedback')

class StudentFeedbackDeliveryWorker:
    def __init__(self,session_factory,trace_settings,exporter,*,owner_reader=None):
        self.sessions=session_factory;self.settings=trace_settings;self.exporter=exporter;self.owner_reader=owner_reader
        if trace_settings.enabled and exporter is not None and not callable(owner_reader):
            raise RuntimeError("feedback_owner_reader_required")
    def run_once(self):
        if not self.settings.enabled or self.exporter is None:return False
        scope=self.exporter.student_feedback_scope(self.settings)
        with self.sessions()as session:
            with session.begin():event=claim_feedback(session,scope=scope)
        if event is None:return False
        delivered=False;conflict=False
        try:
            with self.sessions() as session:
                owner=self.owner_reader(session,UUID(event['job_id']))
                session.rollback()
            self.exporter.deliver_student_feedback(event,self.settings,owner_user_id=owner);delivered=True
        except (StudentFeedbackRemoteConflict,PermissionError):conflict=True
        except Exception:
            # Unknown HTTP outcome is pending at the same immutable event UUID.
            # No exception body, request, rating, credential or student text log.
            LOGGER.warning('student_feedback_delivery_unconfirmed')
        with self.sessions()as session:
            with session.begin():
                settled=settle_feedback(session,event_id=event['id'],fence=event['fence'],delivered=delivered,conflict=conflict)
        return settled


@asynccontextmanager
async def running_student_feedback_delivery(session_factory,trace_settings,exporter,*,owner_reader=None):
    if not trace_settings.enabled or exporter is None:
        yield;return
    worker=StudentFeedbackDeliveryWorker(session_factory,trace_settings,exporter,owner_reader=owner_reader);stop=asyncio.Event()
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
