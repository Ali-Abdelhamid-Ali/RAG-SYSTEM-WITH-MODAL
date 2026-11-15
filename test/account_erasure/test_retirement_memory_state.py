"""Only epoch-attributed conversation state participates in the SQL pass."""
from uuid import uuid4
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access import StudentAccessContext
from scr.stores.access.retirement_operation import RetirementOperationConflict
from retirement_sql_fixture import SQLFinalizerFixture


class MemoryFinalizerTests(SQLFinalizerFixture):
    def state(self, epoch, *, site='site', channel='channel'):
        access = StudentAccessContext(user_id=self.owner, role='student', course_offering_ids=(), identity_epoch=epoch)
        with self.factory.begin() as s:
            state = ChatMemoryRepository(s).ensure_native_conversation_state(access=access, state_id=uuid4(),
                site=site, channel_id=channel, enable_default_title=True)
            state.summary = 'synthetic summary'
            return state.id

    def test_v2_state_is_removed_and_other_epoch_preserved(self):
        mine = self.state(self.epoch); other = self.state('b'*64)
        self.assertEqual(self.run_final()['memory_states'], 1)
        with self.factory() as s:
            self.assertIsNone(s.get(UserMemoryFact, mine)); self.assertIsNotNone(s.get(UserMemoryFact, other))

    def test_legacy_null_state_refuses_without_deleting_proven_state(self):
        mine = self.state(self.epoch); legacy = self.state(None)
        with self.assertRaises(RetirementOperationConflict): self.run_final()
        with self.factory() as s:
            self.assertIsNotNone(s.get(UserMemoryFact, mine)); self.assertIsNotNone(s.get(UserMemoryFact, legacy))
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

    def test_forged_v2_provenance_refuses(self):
        mine = self.state(self.epoch)
        with self.factory.begin() as s: s.get(UserMemoryFact, mine).raven_provenance_key = 'wrong'
        with self.assertRaises(RetirementOperationConflict): self.run_final()
        with self.factory() as s: self.assertIsNotNone(s.get(UserMemoryFact, mine))
