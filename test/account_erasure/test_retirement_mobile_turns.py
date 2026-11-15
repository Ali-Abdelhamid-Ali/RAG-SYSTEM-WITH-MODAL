"""Mobile turns use the durable job binding, never owner name alone."""
from uuid import uuid4
from scr.shared.mobile_channel import mobile_channel_id, mobile_message_id
from scr.integrations.raven_job_contract import deterministic_job_id
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class MobileTurnFinalizerTests(SQLFinalizerFixture):
    def add_turn(self, *, owner, job_owner=None, job_epoch=None, job_channel=None, job_site='site', include_job=True):
        request = uuid4()
        channel = mobile_channel_id('site', owner, 'course')
        message = mobile_message_id(request)
        job_id = deterministic_job_id('site', channel, message, 0)
        with self.factory.begin() as s:
            if include_job:
                s.add(RagChatJob(id=job_id, job_key=job_id.hex, kind='answer', owner_user_id=job_owner or owner,
                    owner_identity_epoch=job_epoch, site=job_site, channel_id=job_channel or channel, question_message_id=message))
            s.add(MobileAssistantTurn(job_id=job_id, owner_user_id=owner, request_id=str(request), site='site',
                channel_id=channel, course='course', mode='quick', question_digest='a'*64))
        return job_id

    def test_bound_turn_removed_before_job_and_other_owner_preserved(self):
        mine = self.add_turn(owner=self.owner, job_epoch=self.epoch)
        other = self.add_turn(owner='two@example.invalid', job_epoch='b'*64)
        result = self.run_final()
        self.assertEqual((result['mobile_turns'], result['jobs']), (1, 1))
        with self.factory() as s:
            self.assertIsNone(s.get(MobileAssistantTurn, mine)); self.assertIsNone(s.get(RagChatJob, mine))
            self.assertIsNotNone(s.get(MobileAssistantTurn, other)); self.assertIsNotNone(s.get(RagChatJob, other))

    def test_missing_null_or_mismatched_binding_refuses_and_rolls_back(self):
        for case in ('missing', 'null', 'owner', 'channel', 'site'):
            with self.subTest(case=case):
                mine = self.add_turn(owner=self.owner, include_job=case != 'missing',
                    job_epoch=None if case == 'null' else ('b'*64 if case == 'epoch' else self.epoch),
                    job_owner='two@example.invalid' if case == 'owner' else self.owner,
                    job_channel='other' if case == 'channel' else None,
                    job_site='other' if case == 'site' else 'site')
                with self.assertRaises(RetirementOperationConflict): self.run_final()
                with self.factory.begin() as s:
                    self.assertIsNotNone(s.get(MobileAssistantTurn, mine))
                    self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))
                    s.delete(s.get(MobileAssistantTurn, mine))
                    job = s.get(RagChatJob, mine)
                    if job is not None: s.delete(job)

    def test_other_site_turn_and_job_remain(self):
        other = self.add_turn(owner=self.owner, job_epoch=self.epoch, job_site='other')
        with self.factory.begin() as session:
            session.get(MobileAssistantTurn, other).site = 'other'
        self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(MobileAssistantTurn, other))
            self.assertIsNotNone(session.get(RagChatJob, other))
