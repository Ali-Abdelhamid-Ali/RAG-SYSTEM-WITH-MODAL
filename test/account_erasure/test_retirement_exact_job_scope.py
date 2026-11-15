"""SQL collation aliases are never included in one account's job cleanup."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from uuid import uuid4
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.stores.access.retirement_job_images import erase_current_job_images
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest


class ExactJobScopeTest(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)
        connection = self.engine.raw_connection()
        try:
            connection.driver_connection.create_collation('utf8mb4_unicode_ci',
                lambda a,b: (a.casefold()>b.casefold())-(a.casefold()<b.casefold()))
        finally:
            connection.close()

    def job(self, owner, epoch):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=owner,
                owner_identity_epoch=epoch, site='site', channel_id=ident.hex, question_message_id='question'))
        return ident

    def test_finalizer_keeps_case_alias_same_epoch_and_replays(self):
        own = self.job(self.owner, self.epoch)
        alias = self.job(self.owner.upper(), self.epoch)
        self.assertEqual(stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData()), 1)
        result = self.run_final()
        self.assertEqual(result['jobs'], 1)
        with self.factory() as session:
            self.assertIsNone(session.get(RagChatJob, own))
            self.assertIsNotNone(session.get(RagChatJob, alias))
        self.assertEqual(self.run_final(), result)

    def test_image_preflight_does_not_classify_alias(self):
        alias = self.job(self.owner.upper(), self.epoch)
        with self.factory.begin() as session:
            session.add(MobileAssistantTurn(job_id=alias, owner_user_id=self.owner.upper(), request_id='bad',
                site='site', channel_id='forged', course='course', mode='quick', question_digest='a'*64))
        with self.factory.begin() as session:
            operation = session.get(IdentityRetirementOperation, 'operation-123')
            self.assertEqual(erase_current_job_images(session, operation, image_data=create_erasure_ports().answering_sql, job_data=RetirementJobData(), preflight=True), {})

    def test_terminal_stage_refuses_without_mutating_late_null_job(self):
        late = self.job(self.owner, None)
        with self.factory.begin() as session:
            session.get(IdentityRetirementOperation, 'operation-123').state = 'sql_pass_completed'
        with self.assertRaises(RetirementOperationConflict):
            stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData())
        with self.factory() as session:
            self.assertIsNone(session.get(RagChatJob, late).owner_identity_epoch)
