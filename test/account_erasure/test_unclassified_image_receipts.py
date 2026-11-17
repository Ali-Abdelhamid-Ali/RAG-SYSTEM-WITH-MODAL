"""Receipt compatibility for unclassified image-key absence evidence."""
import json
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import update
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.stores.access.retirement_completion_contract import CompletionCommand
from scr.stores.access.retirement_completion_execute import execute_retirement_completion
from scr.stores.access.retirement_completion_ready import prepare_readiness_locked
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_tenant import RetirementTenantScope
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture


class UnclassifiedReceiptTests(SyntheticSQLFinalizerFixture):
    def _job(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer',
                owner_user_id=self.owner, owner_identity_epoch=self.epoch, site='site',
                channel_id='raven-channel', question_message_id='raven-question'))
        return ident

    def _ready(self):
        body = dict(reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
        return prepare_readiness_locked(self.factory, body, barrier_token=self.token, ports=create_erasure_ports())

    def _remove_coverage_from_receipt(self):
        with self.factory.begin() as session:
            receipt = session.get(RetirementSQLReceipt, 'operation-123')
            counts = json.loads(receipt.counts_json)
            self.assertEqual(counts['unclassified_job_origin_count'], 1)
            counts.pop('unclassified_image_keys_checked', None)
            counts.pop('unclassified_image_root_fingerprint', None)
            session.execute(update(RetirementSQLReceipt).where(
                RetirementSQLReceipt.reference == 'operation-123').values(counts_json=json.dumps(counts, sort_keys=True)))

    def test_actual_absence_records_coverage_and_allows_readiness(self):
        self._job()
        counts = self.run_final()
        self.assertEqual(counts['unclassified_image_keys_checked'], MAX_QUESTION_IMAGES)
        self.assertEqual(len(counts['unclassified_image_root_fingerprint']), 64)
        self.assertTrue(self._ready()['data_erasure_ready'])

    def test_old_receipt_with_unclassified_job_refuses_readiness(self):
        self._job()
        self.run_final()
        self._remove_coverage_from_receipt()
        with self.assertRaises(RetirementOperationConflict):
            self._ready()

    def test_finalizer_replay_rejects_old_unclassified_receipt(self):
        self._job()
        self.run_final()
        self._remove_coverage_from_receipt()
        with self.assertRaises(RetirementOperationConflict):
            self.run_final()

    def test_old_receipt_with_no_unclassified_jobs_keeps_its_limited_scope(self):
        self.run_final()
        with self.factory.begin() as session:
            receipt = session.get(RetirementSQLReceipt, 'operation-123')
            counts = json.loads(receipt.counts_json)
            self.assertEqual(counts['unclassified_job_origin_count'], 0)
            counts.pop('unclassified_image_keys_checked', None)
            counts.pop('unclassified_image_root_fingerprint', None)
            session.execute(update(RetirementSQLReceipt).where(
                RetirementSQLReceipt.reference == 'operation-123').values(counts_json=json.dumps(counts, sort_keys=True)))
        self.assertTrue(self._ready()['data_erasure_ready'])

    def test_terminal_rechecks_receipt_after_readiness(self):
        self._job()
        self.run_final()
        ready = self._ready()
        command = CompletionCommand(site='site', reference='operation-123', ready_digest=ready['ready_digest'],
            college_completion_digest='d' * 64, retained_user_name='retired-' + 'c' * 32 + '@account.invalid')
        self._remove_coverage_from_receipt()
        self.token.close()
        with self.assertRaises(RetirementOperationConflict):
            execute_retirement_completion(self.factory, command, request_body=command.wire_bytes(),
                worker_barrier=self.barrier, tenant_scope=RetirementTenantScope(site='site'), ports=create_erasure_ports())

    def test_lstat_failure_preserves_sql_attribution(self):
        ident = self._job()
        with patch('scr.integrations.retirement_image_storage.verify_image_path_absent',
                   side_effect=PermissionError('synthetic failure')):
            with self.assertRaises(RetirementOperationConflict):
                self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob, ident))
            self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))

    def test_malformed_coverage_receipts_never_create_readiness(self):
        self._job()
        valid = self.run_final()
        missing_count = dict(valid)
        del missing_count['unclassified_job_origin_count']
        cases = {
            'empty': {},
            'missing count': missing_count,
            'null count': dict(valid, unclassified_job_origin_count=None),
            'boolean count': dict(valid, unclassified_job_origin_count=True),
            'negative count': dict(valid, unclassified_job_origin_count=-1),
            'wrong checked': dict(valid, unclassified_image_keys_checked=MAX_QUESTION_IMAGES - 1),
            'boolean checked': dict(valid, unclassified_image_keys_checked=True),
            'bad root': dict(valid, unclassified_image_root_fingerprint='not-a-digest'),
            'null root': dict(valid, unclassified_image_root_fingerprint=None),
        }
        for label, counts in cases.items():
            with self.subTest(case=label):
                with self.factory.begin() as session:
                    session.execute(update(RetirementSQLReceipt).where(
                        RetirementSQLReceipt.reference == 'operation-123').values(counts_json=json.dumps(counts)))
                with self.assertRaises(RetirementOperationConflict):
                    self._ready()
