"""The scoped SQL pass removes only feedback owned by its current jobs."""
from datetime import datetime, timezone
from uuid import uuid4
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class FeedbackCascadeTests(SQLFinalizerFixture):
    def test_current_and_bound_legacy_feedback_cascade(self):
        StudentFeedbackEvent.__table__.create(self.engine)
        current, legacy = uuid4(), uuid4()
        with self.factory.begin() as session:
            for ident, epoch in ((current, self.epoch), (legacy, None)):
                session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                    owner_identity_epoch=epoch, site='site', channel_id=ident.hex, question_message_id='question'))
            session.flush()
            for ident in (current, legacy):
                session.add(StudentFeedbackEvent(id=str(ident), job_id=ident, revision=1, rating='like',
                    event_state='set', accepted_at=datetime.now(timezone.utc)))
        with self.factory() as session:
            self.assertEqual(session.connection().exec_driver_sql('PRAGMA foreign_keys').scalar(), 1)
        self.run_final()
        with self.factory() as session:
            self.assertIsNone(session.get(RagChatJob, current))
            self.assertIsNone(session.get(StudentFeedbackEvent, str(current)))
            self.assertIsNone(session.get(RagChatJob, legacy))
            self.assertIsNone(session.get(StudentFeedbackEvent, str(legacy)))
