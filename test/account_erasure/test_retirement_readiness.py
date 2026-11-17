"""Readiness binds actual local receipts; it never means College completion."""
import json
from uuid import uuid4
from sqlalchemy import delete, select
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.DB.models.retirement_trace import RetirementTraceScopeReceipt
from scr.stores.access.retirement_completion_ready import prepare_readiness_locked
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.trace_attempt_ledger import TraceAttemptLedger


class ReadinessTest(SyntheticSQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        self.body = dict(reference='operation-123', site='site',
                         owner_user_id=self.owner, identity_epoch=self.epoch)

    def ready(self, body=None):
        return prepare_readiness_locked(self.factory, body or self.body, barrier_token=self.token, ports=create_erasure_ports())

    def assert_no_ready_row(self):
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementCompletion, self.body['reference']))

    def test_verified_ready_is_stable_and_does_not_claim_account_completion(self):
        self.run_final()
        result = self.ready()
        self.assertIs(result['data_erasure_ready'], True)
        self.assertIs(result['account_deletion_complete'], False)
        self.assertEqual(result, self.ready())
        self.assertNotIn(self.owner, json.dumps(result))
        self.assertNotIn(self.epoch, json.dumps(result))
        with self.factory() as session:
            row = session.get(RetirementCompletion, self.body['reference'])
            self.assertEqual(row.state, 'ready')
            self.assertEqual(row.ready_digest, result['ready_digest'])

    def test_missing_sql_phase_does_not_create_ready_receipt(self):
        self.ensure_synthetic_trace_receipt()
        with self.assertRaises(RetirementOperationConflict): self.ready()
        self.assert_no_ready_row()

    def test_missing_trace_or_raven_receipt_refuses_after_sql(self):
        self.run_final()
        with self.factory.begin() as session:
            session.execute(delete(RetirementTraceScopeReceipt))
        with self.assertRaises(RetirementOperationConflict): self.ready()
        self.assert_no_ready_row()

    def test_missing_college_ack_refuses_after_sql(self):
        self.run_final()
        with self.factory.begin() as session:
            session.execute(delete(RetirementRavenReceipt))
        with self.assertRaises(RetirementOperationConflict): self.ready()
        self.assert_no_ready_row()

    def add_job(self, *, epoch=None, site='site'):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', site=site,
                owner_user_id=self.owner, owner_identity_epoch=epoch or self.epoch,
                channel_id='late', question_message_id='late-question'))

    def test_late_owned_content_refuses_readiness(self):
        self.run_final(); self.add_job()
        with self.assertRaises(RetirementOperationConflict): self.ready()
        self.assert_no_ready_row()

    def test_known_other_epoch_and_site_content_are_preserved(self):
        self.run_final(); self.add_job(epoch='b' * 64); self.add_job(site='other')
        self.assertIs(self.ready()['data_erasure_ready'], True)
        with self.factory() as session:
            self.assertEqual(len(list(session.scalars(select(RagChatJob.id)))), 2)

    def test_changed_binding_refuses_without_creating_a_new_raw_subject(self):
        self.run_final()
        with self.assertRaises(RetirementOperationConflict):
            self.ready(dict(self.body, owner_user_id='other@example.invalid'))
        self.assert_no_ready_row()
        with self.factory() as session:
            subjects = list(session.scalars(select(IdentityRetirementSubject.owner_user_id)))
            self.assertEqual(subjects, [self.owner])

    def test_late_unknown_export_blocks_ready_after_sql(self):
        self.run_final()
        TraceAttemptLedger(self.tmp.name).begin(site='site', owner=self.owner, epoch=self.epoch,
            project_fingerprint='a' * 64, root_id=uuid4(), job_id=uuid4(), kind='answer')
        with self.assertRaises(RetirementOperationConflict): self.ready()
        self.assert_no_ready_row()
