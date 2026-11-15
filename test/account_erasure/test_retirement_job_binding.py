"""Legacy jobs follow nominal retirement only before Raven evidence is frozen."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from uuid import uuid4
from sqlalchemy import select
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.integrations.raven_job_contract import deterministic_job_id
from scr.shared.mobile_channel import mobile_channel_id, mobile_message_id
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_document
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation


class JobBindingTest(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)

    def job(self, *, owner=None, site='site', epoch=None):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=owner or self.owner,
                owner_identity_epoch=epoch, site=site, channel_id='native-channel', question_message_id='question'))
        return ident

    def stage(self):
        return stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData())

    def test_owner_site_and_old_epochs_remain_separate(self):
        mine = self.job(); other = self.job(owner='other@example.invalid')
        other_site = self.job(site='other'); other_epoch = self.job(epoch='b'*64)
        self.assertEqual(self.stage(), 1); self.assertEqual(self.stage(), 1)
        with self.factory() as session:
            self.assertEqual(session.get(RagChatJob, mine).owner_identity_epoch, self.epoch)
            self.assertIsNone(session.get(RagChatJob, other).owner_identity_epoch)
            self.assertIsNone(session.get(RagChatJob, other_site).owner_identity_epoch)
            self.assertEqual(session.get(RagChatJob, other_epoch).owner_identity_epoch, 'b'*64)
            document = current_raven_manifest_document(session, session.get(IdentityRetirementOperation, 'operation-123'), job_data=RetirementJobData())
            self.assertEqual(document['items'][0]['job_id'], str(mine))

    def test_case_insensitive_sql_match_does_not_bind_different_spelling(self):
        connection = self.engine.raw_connection()
        try:
            connection.driver_connection.create_collation('utf8mb4_unicode_ci',
                lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()))
        finally:
            connection.close()
        mine = self.job(); other = self.job(owner=self.owner.upper())
        self.assertEqual(self.stage(), 1)
        with self.factory() as session:
            self.assertEqual(session.get(RagChatJob, mine).owner_identity_epoch, self.epoch)
            self.assertIsNone(session.get(RagChatJob, other).owner_identity_epoch)

    def test_no_revocation_or_closed_lock_refuses_mutation(self):
        mine = self.job()
        with self.factory.begin() as session:
            session.delete(session.get(RetirementCacheDrain, 'operation-123'))
        with self.assertRaises(RetirementOperationConflict): self.stage()
        self.token.close()
        with self.assertRaises(RetirementOperationConflict): self.stage()
        with self.factory() as session: self.assertIsNone(session.get(RagChatJob, mine).owner_identity_epoch)

    def test_prior_manifest_or_ack_prevents_reinterpretation(self):
        for prior in ('manifest', 'receipt'):
            with self.subTest(prior=prior):
                with self.factory.begin() as session:
                    if prior == 'manifest':
                        session.add(RetirementRavenManifest(reference='operation-123', job_id=str(uuid4()),
                            site='site', owner_user_id=self.owner, identity_epoch=self.epoch, channel_id='c',
                            question_message_id='q', source_kind='unclassified'))
                    else:
                        session.add(RetirementRavenReceipt(reference='operation-123', manifest_digest='a'*64, signed_ack='{}'))
                mine = self.job()
                with self.assertRaisesRegex(RetirementOperationConflict, 'existing Raven evidence'): self.stage()
                with self.factory.begin() as session:
                    self.assertIsNone(session.get(RagChatJob, mine).owner_identity_epoch)
                    session.delete(session.get(RagChatJob, mine))
                    for row in session.scalars(select(RetirementRavenManifest)): session.delete(row)
                    receipt = session.get(RetirementRavenReceipt, 'operation-123')
                    if receipt: session.delete(receipt)

    def test_mobile_origin_checked_before_binding_and_not_exported(self):
        request = uuid4(); channel = mobile_channel_id('site', self.owner, 'course', None)
        message = mobile_message_id(request); ident = deterministic_job_id('site', channel, message, 0)
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=None, site='site', channel_id=channel, question_message_id=message))
            session.add(MobileAssistantTurn(job_id=ident, owner_user_id=self.owner, request_id=str(uuid4()),
                site='site', channel_id=channel, course='course', mode='quick', question_digest='a'*64))
        with self.assertRaises(RetirementOperationConflict): self.stage()
        with self.factory.begin() as session:
            self.assertIsNone(session.get(RagChatJob, ident).owner_identity_epoch)
            session.get(MobileAssistantTurn, ident).request_id = str(request)
        self.assertEqual(self.stage(), 1)
        with self.factory() as session:
            self.assertEqual(session.get(RetirementRavenManifest, ('operation-123', str(ident))).source_kind, 'mobile_verified')
            self.assertEqual(current_raven_manifest_document(session, session.get(IdentityRetirementOperation, 'operation-123'), job_data=RetirementJobData())['items'], [])
        result = self.run_final()
        self.assertEqual((result['jobs'], result['mobile_turns']), (1, 1))
        with self.factory() as session:
            self.assertIsNone(session.get(RagChatJob, ident))
            self.assertIsNone(session.get(MobileAssistantTurn, ident))
