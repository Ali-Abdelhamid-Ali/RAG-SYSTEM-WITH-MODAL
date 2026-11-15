"""Real acceptance, course choice and fenced summary share the stored epoch."""
from datetime import datetime, timedelta
from pathlib import Path
import sys
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scr.DB.crud.jobs import JobLeaseLost, RagChatJobRepository
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.integrations.raven_job_service import NativeRavenConversationStateStore, preselect_native_course
from scr.stores.access import StudentAccessContext
import test_job_epoch_service as fixture


class EpochJobFlowTests(unittest.TestCase):
    setUp = fixture.ServiceReplayTests.setUp
    accept = fixture.ServiceReplayTests.accept

    def test_accept_choice_and_worker_summary_are_scoped(self):
        self.service._native_state_store_factory = lambda: NativeRavenConversationStateStore(self.factory)
        accepted = self.accept()
        owner = self.source.owner_user_id
        access = StudentAccessContext(user_id=owner, role='student', course_offering_ids=(), identity_epoch='a'*64)
        wrong = StudentAccessContext(user_id=owner, role='student', course_offering_ids=(), identity_epoch='b'*64)
        preselect_native_course(self.factory, owner_user_id=owner, site='site', channel_id='channel',
                                course_key='course-1', identity_epoch=access.identity_epoch)
        with self.factory.begin() as session:
            repo = ChatMemoryRepository(session)
            state = repo.get_native_conversation_state(access=access, site='site', channel_id='channel')
            self.assertEqual(state.owner_identity_epoch, 'a'*64)
            self.assertEqual(repo.get_course_selection(access=access,site='site',channel_id='channel').selected, ('course-1',))
            self.assertTrue(repo.get_course_selection(access=wrong,site='site',channel_id='channel').empty)
            job = RagChatJobRepository(session).accept_or_coalesce_native_summary(access=access,job_id=uuid4(),
                site='site',channel_id='channel',question_message_id='message',question='hello')
            self.assertEqual(job.owner_identity_epoch,'a'*64)
            job.state = 'generating'; job.lease_fence = 1; job.lease_expires_at = datetime.utcnow() + timedelta(minutes=1)
            summary_id = job.id; coalesce = job.summary_coalesce_version
        with self.factory.begin() as session:
            repo = RagChatJobRepository(session)
            args = dict(job_id=summary_id, lease_fence=1,expected_coalesce_version=coalesce,expected_version=0,
                        expected_watermark_message_id=None,summary='summary',summary_token_count=1,watermark_message_id='reply')
            with self.assertRaises(JobLeaseLost): repo.complete_native_summary_if_fenced(access=wrong,**args)
            self.assertTrue(repo.complete_native_summary_if_fenced(access=access,**args))
        with self.factory() as session:
            row = ChatMemoryRepository(session).get_native_conversation_state(access=access,site='site',channel_id='channel')
            self.assertEqual(row.summary,'summary')
            self.assertIsNone(ChatMemoryRepository(session).get_native_conversation_state(access=wrong,site='site',channel_id='channel'))
            self.assertEqual(session.get(UserMemoryFact,row.id).owner_identity_epoch,'a'*64)


if __name__ == '__main__': unittest.main()
