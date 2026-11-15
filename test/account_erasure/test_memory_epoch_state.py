"""Account epochs isolate conversation state without adopting legacy rows."""
from pathlib import Path
import sys
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.course_selection import CourseSelectionState
from scr.stores.access import StudentAccessContext


class MemoryEpochTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, 'connect')
        def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
        UserMemoryFact.__table__.create(engine)
        self.factory = sessionmaker(engine, expire_on_commit=False)
        self.state_id = uuid4()
        self.legacy = StudentAccessContext(user_id='student@example.org',role='student',course_offering_ids=())
        self.old = StudentAccessContext(user_id=self.legacy.user_id,role='student',course_offering_ids=(),identity_epoch='a'*64)
        self.new = StudentAccessContext(user_id=self.legacy.user_id,role='student',course_offering_ids=(),identity_epoch='b'*64)

    def ensure(self, session, access):
        return ChatMemoryRepository(session).ensure_native_conversation_state(access=access, state_id=self.state_id,
            site='site', channel_id='channel', enable_default_title=False)

    def test_55_legacy_states_are_not_rebound_or_modified(self):
        with self.factory.begin() as session:
            repo = ChatMemoryRepository(session)
            for index in range(55):
                row = repo.ensure_native_conversation_state(access=self.legacy, state_id=uuid4(), site='site',
                    channel_id=f'legacy-{index}', enable_default_title=False)
                row.summary = f'legacy-{index}'
        with self.factory.begin() as session:
            repo = ChatMemoryRepository(session)
            self.assertIsNone(repo.get_native_conversation_state(access=self.new, site='site', channel_id='legacy-0'))
            repo.ensure_native_conversation_state(access=self.new, state_id=uuid4(), site='site',
                                                 channel_id='legacy-0', enable_default_title=False)
        with self.factory() as session:
            rows = list(session.scalars(select(UserMemoryFact).where(UserMemoryFact.owner_identity_epoch.is_(None))))
            self.assertEqual(len(rows), 55)
            self.assertEqual({row.summary for row in rows}, {f'legacy-{index}' for index in range(55)})

    def test_legacy_and_recreated_epoch_have_distinct_state_and_cas(self):
        with self.factory.begin() as session:
            legacy = self.ensure(session, self.legacy); legacy.summary = 'legacy summary'; legacy.summary_version = 4
            old = self.ensure(session, self.old); old.summary = 'old summary'; old.summary_version = 2
            new = self.ensure(session, self.new)
            self.assertEqual(len({legacy.id,old.id,new.id}), 3)
            self.assertEqual((legacy.owner_identity_epoch,old.owner_identity_epoch,new.owner_identity_epoch),(None,'a'*64,'b'*64))
        with self.factory.begin() as session:
            repo = ChatMemoryRepository(session)
            self.assertIsNone(repo.load_native_conversation_memory(access=self.new,site='site',channel_id='channel').summary)
            self.assertTrue(repo.compare_and_set_native_summary(access=self.new,site='site',channel_id='channel',
                expected_version=0,expected_watermark_message_id=None,summary='new summary',summary_token_count=2,
                watermark_message_id='message-1'))
            self.assertEqual(repo.get_native_conversation_state(access=self.old,site='site',channel_id='channel').summary,'old summary')
            self.assertEqual(repo.get_native_conversation_state(access=self.legacy,site='site',channel_id='channel').summary,'legacy summary')
            self.assertEqual(repo.get_course_selection(access=self.new,site='site',channel_id='channel'),CourseSelectionState())


if __name__ == '__main__': unittest.main()
