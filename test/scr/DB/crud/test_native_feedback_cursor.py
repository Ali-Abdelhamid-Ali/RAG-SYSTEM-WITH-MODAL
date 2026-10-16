"""Required real owned MariaDB tests; offline source preparation does not execute these."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
import pytest
from sqlalchemy import select,func
from sqlalchemy.orm import Session
from scr.DB.models import RagChatJob,MessageFeedback
from scr.DB.models.student_feedback_event import StudentFeedbackEvent as Event
from scr.DB.crud.answer_read_model import AnswerReadModel
from scr.DB.crud.conversation_activity import NativeConversationActivityRepository,ConversationActivityConflict
from scr.DB.crud import student_feedback_events
from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert
from ._native_rows import seed_delivered_native_answer,verified_source
pytestmark=pytest.mark.non_rag_mariadb

def seed(engine):
    assert engine.dialect.name in ('mysql','mariadb'),'real MariaDB required, never SQLite substitute'
    channel='native-feedback-'+uuid4().hex
    with Session(engine)as session:
        with session.begin():
            row=seed_delivered_native_answer(session,owner='synthetic.student@example.invalid',channel=channel,question_id='question',answer_id='reply',question='synthetic question',answer='synthetic answer')
            job=row.id
    return job,verified_source(owner='synthetic.student@example.invalid',channel=channel,message_id='reply',content='synthetic answer',role='assistant')
def write(session,source,revision,rating):
    return NativeConversationActivityRepository(session).set_feedback(source=source,payload=NativeMessageFeedbackUpsert(feedback=rating,native_source_revision=revision),delivered_answers=AnswerReadModel(session))

def test_native_cursor_clear_stale_conflict_legacy_and_immutable_events(migrated_native_schema):
    engine=migrated_native_schema;job,source=seed(engine)
    for revision,rating in [(1,'like'),(2,None)]:
        with Session(engine)as session:
            with session.begin():assert write(session,source,revision,rating)['native_source_status']=='applied'
    with Session(engine)as session:
        with session.begin():assert write(session,source,1,'like')['native_source_status']=='stale'
    with Session(engine)as session:
        with session.begin():assert write(session,source,2,None)['native_source_status']=='duplicate'
    with pytest.raises(ConversationActivityConflict),Session(engine)as session,session.begin():write(session,source,2,'dislike')
    with pytest.raises(ConversationActivityConflict),Session(engine)as session,session.begin():write(session,source,None,'like')
    with Session(engine)as session:
        assert session.get(RagChatJob,job).native_feedback_source_revision==2
        assert session.scalar(select(func.count()).select_from(MessageFeedback).where(MessageFeedback.raven_message_id=='reply',MessageFeedback.raven_channel_id==source.conversation_channel_id))==0
        events=session.scalars(select(Event).where(Event.job_id==job).order_by(Event.revision)).all()
        assert [(e.event_state,e.rating)for e in events]==[('set','like'),('cleared',None)]
        assert events[1].supersedes==events[0].id

def test_native_cursor_and_feedback_outbox_rollback_together_at_queue_cap(migrated_native_schema,monkeypatch):
    engine=migrated_native_schema;job,source=seed(engine);monkeypatch.setattr(student_feedback_events,'QUEUE_CAP',0)
    with pytest.raises(student_feedback_events.FeedbackQueueFull),Session(engine)as session,session.begin():write(session,source,1,'like')
    with Session(engine)as session:
        row=session.get(RagChatJob,job);assert row.native_feedback_source_revision is None and row.native_feedback_source_digest is None
        assert session.scalar(select(func.count()).select_from(Event).where(Event.job_id==job))==0
        assert session.scalar(select(func.count()).select_from(MessageFeedback).where(MessageFeedback.raven_channel_id==source.conversation_channel_id))==0

def test_concurrent_native_source_revisions_cannot_regress_feedback(migrated_native_schema):
    engine=migrated_native_schema;job,source=seed(engine);barrier=Barrier(2)
    def send(revision,rating):
        barrier.wait(timeout=10)
        with Session(engine)as session:
            with session.begin():return write(session,source,revision,rating)
    with ThreadPoolExecutor(max_workers=2)as pool:
        futures=[pool.submit(send,1,'like'),pool.submit(send,2,'dislike')]
        for f in futures:f.result(timeout=30)
    with Session(engine)as session:
        assert session.get(RagChatJob,job).native_feedback_source_revision==2
        row=session.scalar(select(MessageFeedback).where(MessageFeedback.raven_channel_id==source.conversation_channel_id));assert row.feedback=='dislike'
        latest=session.scalar(select(Event).where(Event.job_id==job).order_by(Event.revision.desc()).limit(1));assert latest.rating=='dislike'
