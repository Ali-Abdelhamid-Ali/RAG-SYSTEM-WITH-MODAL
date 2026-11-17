"""Durable mobile provenance avoids exporting mobile IDs, while College ACK remains required."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
from uuid import uuid4
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.integrations.raven_job_contract import deterministic_job_id, deterministic_reply_id
from scr.shared.mobile_channel import mobile_channel_id, mobile_general_channel_id, mobile_message_id
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_document
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture, record_synthetic_raven_receipt


class RavenOriginTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)

    def mobile(self, *, course="course", conversation=None, delivered=False):
        request = uuid4()
        channel = (mobile_channel_id("site", self.owner, course, conversation) if course
                   else mobile_general_channel_id("site", self.owner, conversation))
        message = mobile_message_id(request); ident = deterministic_job_id('site', channel, message, 0)
        with self.factory.begin() as s:
            s.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id=channel, question_message_id=message,
                raven_reply_message_id=str(deterministic_reply_id('site', channel, message, 0)) if delivered else None))
            s.add(MobileAssistantTurn(job_id=ident, owner_user_id=self.owner, request_id=str(request), site='site',
                channel_id=channel, course=course, conversation_id=conversation, mode='quick', question_digest='a'*64))
        return ident

    def stage(self):
        return stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData())

    def final(self):
        self.ensure_synthetic_trace_receipt()
        return finalize_retirement_sql(self.factory, ports=create_erasure_ports(), reference='operation-123', barrier_token=self.token,
                                       semantic_root=self.tmp.name, image_root=self.tmp.name,
                                       image_store=FileMobileImageStore(self.tmp.name,min_free_bytes=0,sweep_seconds=60))

    def test_mobile_only_still_requires_raven_receipt(self):
        ident = self.mobile()
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'): self.final()
        record_synthetic_raven_receipt(self.factory, reference='operation-123', barrier_token=self.token)
        result = self.final()
        self.assertEqual((result['jobs'], result['mobile_turns']), (1, 1))
        with self.factory() as s:
            self.assertEqual(s.get(RetirementRavenManifest, ('operation-123', str(ident))).source_kind, 'mobile_verified')
            self.assertIsNotNone(s.get(RetirementRavenReceipt, 'operation-123'))

    def test_mixed_exports_only_unclassified_and_waits(self):
        mobile = self.mobile(); native = uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=native, job_key=native.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='raven-channel', question_message_id='question'))
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'): self.final()
        with self.factory() as s:
            document = current_raven_manifest_document(s, s.get(IdentityRetirementOperation, 'operation-123'), job_data=RetirementJobData())
            self.assertEqual([item['job_id'] for item in document['items']], [str(native)])
            self.assertIsNotNone(s.get(RagChatJob, mobile)); self.assertIsNotNone(s.get(RagChatJob, native))

    def test_spoofed_mobile_prefix_without_turn_stays_unclassified(self):
        ident = uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='mobile:fake', question_message_id='mobile:fake'))
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'): self.final()
        with self.factory() as s:
            self.assertEqual(s.get(RetirementRavenManifest, ('operation-123', str(ident))).source_kind, 'unclassified')

    def test_turn_link_to_different_job_is_not_mobile_proof(self):
        ident = self.mobile(); replacement = uuid4()
        with self.factory.begin() as s:
            turn = s.get(MobileAssistantTurn, ident)
            turn.job_id = replacement
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'): self.final()
        with self.factory() as s:
            self.assertEqual(s.get(RetirementRavenManifest, ('operation-123', str(ident))).source_kind, 'unclassified')
            self.assertIsNotNone(s.get(RagChatJob, ident))

    def test_turn_tampering_or_removed_after_staging_never_authorizes(self):
        for case in ('channel', 'request', 'job', 'revision', 'missing'):
            with self.subTest(case=case):
                ident = self.mobile(); self.stage()
                with self.factory.begin() as s:
                    turn, job = s.get(MobileAssistantTurn, ident), s.get(RagChatJob, ident)
                    if case == 'channel': turn.channel_id = 'mobile:forged'
                    if case == 'request': turn.request_id = str(uuid4())
                    if case == 'job': job.question_message_id = 'mobile:forged'
                    if case == 'revision': job.source_revision = 1
                    if case == 'missing': s.delete(turn)
                with self.assertRaises(RetirementOperationConflict): self.final()
                with self.factory.begin() as s:
                    self.assertIsNotNone(s.get(RagChatJob, ident))
                    row = s.get(RetirementRavenManifest, ('operation-123', str(ident)))
                    if row is not None: s.delete(row)
                    row = s.get(MobileAssistantTurn, ident)
                    if row is not None: s.delete(row)
                    s.delete(s.get(RagChatJob, ident))

    def test_general_and_named_conversation_delivered_turns_are_local(self):
        # The delivery's UUID receipt is persisted locally, not a Raven message.
        self.mobile(course="", delivered=True)
        self.mobile(conversation=str(uuid4()), delivered=True)
        self.mobile(course="", conversation=str(uuid4()), delivered=True)
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'): self.final()
        record_synthetic_raven_receipt(self.factory, reference='operation-123', barrier_token=self.token)
        result = self.final()
        self.assertEqual((result["jobs"], result["mobile_turns"]), (3, 3))
        with self.factory() as s:
            self.assertIsNotNone(s.get(RetirementRavenReceipt, "operation-123"))
