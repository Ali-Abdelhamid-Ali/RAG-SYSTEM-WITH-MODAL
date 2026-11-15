"""Actual repositories on SQLite, plus separately required MariaDB coverage."""
from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4
import pytest
from sqlalchemy import create_engine,select,func
from sqlalchemy.orm import Session,sessionmaker
from scr.DB.models import RagChatJob,MessageFeedback
from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event,StudentFeedbackGate as Gate
from scr.DB.models.base import utc_now
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject, IdentityRetirementOperation
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.DB.crud.student_feedback_events import enqueue_feedback,claim_feedback,settle_feedback,FeedbackQueueFull
from scr.DB.crud.answer_read_model import AnswerReadModel
from scr.DB.crud.conversation_activity import NativeConversationActivityRepository
from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert
from ._native_rows import seed_delivered_native_answer,verified_source

@pytest.fixture
def feedback_engine(tmp_path):
    engine=create_engine('sqlite:///'+str(tmp_path/'feedback.sqlite'))
    for table in (RagChatJob.__table__,MessageFeedback.__table__,Gate.__table__,Event.__table__,IdentityRetirementSubject.__table__,IdentityRetirementOperation.__table__,RetirementCompletion.__table__):table.create(engine)
    with engine.begin()as connection:connection.execute(Gate.__table__.insert().values(id=1))
    yield engine
    engine.dispose()


def seed(engine):
    channel='feedback-'+uuid4().hex
    with Session(engine)as session:
        with session.begin():
            job=seed_delivered_native_answer(session,owner='synthetic.student@example.invalid',channel=channel,question_id='question',answer_id='reply',question='private question sentinel',answer='answer sentinel')
            job.owner_identity_epoch = 'a' * 64
            job_id=job.id
    source=verified_source(owner='synthetic.student@example.invalid',channel=channel,message_id='reply',content='answer sentinel',role='assistant')
    return job_id,source


def write(session,source,rating):
    return NativeConversationActivityRepository(session).set_feedback(source=source,
        payload=NativeMessageFeedbackUpsert(feedback=rating,detail='PRIVATE DETAIL DO NOT EXPORT'if rating else None),
        delivered_answers=AnswerReadModel(session))


def check_transaction_revisions(engine,monkeypatch):
    monkeypatch.setenv('RAG_TRACE_EXPORT_ENABLED','false')
    job,source=seed(engine)
    with Session(engine)as session:
        write(session,source,'like');session.rollback()
    with Session(engine)as session:
        assert session.scalar(select(func.count()).select_from(Event))==0
        assert session.scalar(select(func.count()).select_from(MessageFeedback))==0
    for rating in ('like','like','dislike',None,None):
        with Session(engine)as session:
            with session.begin():write(session,source,rating)
    with Session(engine)as session:
        rows=session.scalars(select(Event).where(Event.job_id==job).order_by(Event.revision)).all()
        assert [(r.revision,r.event_state,r.rating)for r in rows]==[(1,'set','like'),(2,'set','dislike'),(3,'cleared',None)]
        assert rows[1].supersedes==rows[0].id and rows[2].supersedes==rows[1].id
        assert len({r.id for r in rows})==3
        assert session.scalar(select(func.count()).select_from(MessageFeedback))==0
        assert not any('question'in c.name or'detail'in c.name or'owner'in c.name for c in Event.__table__.columns)
    return job,source


def test_same_transaction_rollback_api_trace_off_revisions_and_clear(feedback_engine,monkeypatch):
    check_transaction_revisions(feedback_engine,monkeypatch)


def check_claims(engine,monkeypatch):
    job,source=seed(engine)
    for rating in ('like','dislike',None):
        with Session(engine)as session:
            with session.begin():write(session,source,rating)
    now=utc_now()
    with Session(engine)as session:
        with session.begin():first=claim_feedback(session,scope='a'*64,now=now)
    assert first['revision']==1
    with Session(engine)as session:
        with session.begin():assert claim_feedback(session,scope='a'*64,now=now)is None
    with Session(engine)as session:
        with session.begin():again=claim_feedback(session,scope='a'*64,now=now+timedelta(seconds=61))
    assert again['id']==first['id']and again['fence']>first['fence']
    with Session(engine)as session:
        with session.begin():
            assert not settle_feedback(session,event_id=first['id'],fence=first['fence'],delivered=True,now=now+timedelta(seconds=62))
            assert settle_feedback(session,event_id=again['id'],fence=again['fence'],delivered=True,now=now+timedelta(seconds=62))
    with Session(engine)as session:
        with session.begin():second=claim_feedback(session,scope='a'*64,now=now+timedelta(seconds=63))
    assert second['revision']==2
    with Session(engine)as session:
        with session.begin():settle_feedback(session,event_id=second['id'],fence=second['fence'],delivered=False,now=now+timedelta(seconds=64))
    with Session(engine)as session:
        with session.begin():assert claim_feedback(session,scope='b'*64,now=now+timedelta(seconds=600))is None
    with Session(engine)as session:
        rows=session.scalars(select(Event).where(Event.job_id==job).order_by(Event.revision)).all()
        assert [r.status for r in rows]==['delivered','blocked','pending']
        assert rows[1].failure_code=='destination_scope_changed'
    return job,source


def test_ordered_claim_fences_unknown_retry_and_changed_destination(feedback_engine,monkeypatch):
    check_claims(feedback_engine,monkeypatch)


def test_cap_rolls_back_feedback_too(feedback_engine,monkeypatch):
    import scr.DB.crud.student_feedback_events as outbox
    _,source=seed(feedback_engine);monkeypatch.setattr(outbox,'QUEUE_CAP',0)
    with Session(feedback_engine)as session:
        with pytest.raises(FeedbackQueueFull):
            with session.begin():write(session,source,'like')
    with Session(feedback_engine)as session:
        assert session.scalar(select(func.count()).select_from(Event))==0
        assert session.scalar(select(func.count()).select_from(MessageFeedback))==0


def test_default_off_worker_never_opens_session():
    from scr.integrations.student_feedback_delivery import StudentFeedbackDeliveryWorker
    def forbidden():pytest.fail('disabled feedback opened database')
    assert StudentFeedbackDeliveryWorker(forbidden,SimpleNamespace(enabled=False),None).run_once()is False


def test_remote_failure_retries_same_id_without_secret_log(feedback_engine,caplog,tmp_path):
    from scr.integrations.student_feedback_delivery import StudentFeedbackDeliveryWorker
    _,source=seed(feedback_engine)
    with Session(feedback_engine)as session:
        with session.begin():write(session,source,'like')
    class Exporter:
        def student_feedback_scope(self,settings):return'a'*64
        def deliver_student_feedback(self,event,settings,*,owner_user_id):raise RuntimeError('PRIVATE SECRET FAKE TOKEN')
    assert StudentFeedbackDeliveryWorker(sessionmaker(feedback_engine),SimpleNamespace(enabled=True),Exporter(),owner_reader=lambda session,job_id:AnswerReadModel(session).student_feedback_trace_owner(job_id),worker_barrier=RetirementWorkerBarrier(str(tmp_path),sessionmaker(feedback_engine)),job_projection=SQLFeedbackJobProjection()).run_once()
    assert'PRIVATE SECRET'not in caplog.text
    with Session(feedback_engine)as session:
        row=session.scalar(select(Event));assert row.status=='pending'and row.attempts==1 and row.failure_code=='remote_delivery_unconfirmed'


def test_rapid_queued_revision_inherits_predecessor_bound_destination(feedback_engine):
    _,source=seed(feedback_engine)
    for rating in('like','dislike'):
        with Session(feedback_engine)as session:
            with session.begin():write(session,source,rating)
    with Session(feedback_engine)as session:
        with session.begin():first=claim_feedback(session,scope='a'*64)
    with Session(feedback_engine)as session:
        with session.begin():assert settle_feedback(session,event_id=first['id'],fence=first['fence'],delivered=True)
    with Session(feedback_engine)as session:
        with session.begin():assert claim_feedback(session,scope='b'*64)is None
    with Session(feedback_engine)as session:
        second=session.scalar(select(Event).where(Event.revision==2));assert second.status=='blocked'and second.failure_code=='destination_scope_changed'
