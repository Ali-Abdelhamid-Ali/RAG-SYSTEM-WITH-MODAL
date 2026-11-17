"""Before first claim, only owned delivered job metadata licenses root pseudonym."""
from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection
from types import SimpleNamespace
from uuid import UUID
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session,sessionmaker
from scr.DB.crud.answer_read_model import AnswerReadModel,DeliveredAnswerNotFound
from scr.DB.models import RagChatJob
from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event
from scr.integrations.student_feedback_delivery import StudentFeedbackDeliveryWorker
from scr.trace_langsmith import StudentFeedbackRemoteConflict
from test.scr.test_student_feedback_langsmith import event,Client,exporter,SETTINGS,OWNER
from test.scr.DB.crud.test_student_feedback_events import feedback_engine,seed,write

@pytest.mark.parametrize('changed',['missing','wrong_owner','changed_key'])
def test_first_bind_missing_or_changed_student_pseudonym_never_creates_feedback(changed):
    e=event();client=Client(e);settings=SETTINGS
    if changed=='missing':client.root['extra']['metadata'].pop('student_pseudonym')
    elif changed=='wrong_owner':client.root['extra']['metadata']['student_pseudonym']='0'*64
    else:settings=SimpleNamespace(enabled=True,mode='identifiers_only',pseudonym_key=b'z'*32)
    with pytest.raises(StudentFeedbackRemoteConflict):exporter(client).deliver_student_feedback(e,settings,owner_user_id=OWNER)
    assert client.posts==[]


def test_owner_port_selects_metadata_only_and_never_accepts_missing_job():
    statements=[]
    class DB:
        def scalar(self,statement):statements.append(statement);return None
    with pytest.raises(DeliveredAnswerNotFound):AnswerReadModel(DB()).student_feedback_trace_owner(UUID('d0883144-908b-4536-b41a-6625631aef3b'))
    assert len(statements)==1
    statement=statements[0]
    assert [column.name for column in statement.selected_columns]==['owner_user_id']
    assert set(statement.compile().params.values())>= {'answer','delivered'}


def test_worker_refuses_no_longer_delivered_job_before_any_remote_call(feedback_engine,tmp_path):
    job,source=seed(feedback_engine)
    with Session(feedback_engine)as session:
        with session.begin():write(session,source,'like')
    with Session(feedback_engine)as session:
        with session.begin():session.get(RagChatJob,job).state='failed'
    called=[]
    class Remote:
        def student_feedback_scope(self,settings):return'a'*64
        def deliver_student_feedback(self,*args,**kwargs):called.append(args)
    from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
    worker=StudentFeedbackDeliveryWorker(sessionmaker(feedback_engine),SimpleNamespace(enabled=True),Remote(),
        owner_reader=lambda session,job_id:AnswerReadModel(session).student_feedback_trace_owner(job_id),
        worker_barrier=RetirementWorkerBarrier(str(tmp_path),sessionmaker(feedback_engine)),job_projection=SQLFeedbackJobProjection())
    assert worker.run_once()and called==[]
    with Session(feedback_engine)as session:
        row=session.scalar(select(Event));assert row.status=='blocked'and row.failure_code=='remote_binding_conflict'
