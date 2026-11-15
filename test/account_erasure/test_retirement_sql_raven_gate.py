"""SQL pass fails closed until a signed Raven receipt is persisted."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import json
from uuid import uuid4
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture


class RavenGateTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)

    def finalize(self):
        self.ensure_synthetic_trace_receipt()
        return finalize_retirement_sql(self.factory, ports=create_erasure_ports(), reference='operation-123', barrier_token=self.token,
                                       semantic_root=self.tmp.name)

    def test_missing_receipt_commits_manifest_without_deleting_job(self):
        job = uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=job, job_key=job.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='channel', question_message_id='question'))
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'):
            self.finalize()
        with self.factory() as s:
            self.assertIsNotNone(s.get(RagChatJob, job))
            self.assertIsNotNone(s.get(RetirementRavenManifest, ('operation-123', str(job))))
            self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

    def test_empty_jobs_still_require_raven_receipt(self):
        with self.assertRaisesRegex(RetirementOperationConflict, 'acknowledgement'):
            self.finalize()
        with self.factory() as s: self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))

    def test_malformed_receipt_never_authorizes_native_job(self):
        job = uuid4()
        with self.factory.begin() as s:
            s.add(RagChatJob(id=job, job_key=job.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='channel', question_message_id='question'))
            s.add(RetirementRavenReceipt(reference='operation-123', manifest_digest='a'*64,
                                         signed_ack=json.dumps({'scope':'wrong'})))
        with self.assertRaisesRegex(RetirementOperationConflict, 'receipt'): self.finalize()
        with self.factory() as s:
            self.assertIsNotNone(s.get(RagChatJob, job)); self.assertIsNone(s.get(RetirementSQLReceipt, 'operation-123'))
