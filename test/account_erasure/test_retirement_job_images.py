"""Verified job image deletion and SQL receipts use exact durable bindings."""
import os
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
import test_retirement_mobile_turns as turns


class JobImageTests(SQLFinalizerFixture):
    add_turn = turns.MobileTurnFinalizerTests.add_turn

    def setup_images(self):
        job = self.add_turn(owner=self.owner, job_epoch=self.epoch)
        with self.factory() as session:
            row = session.get(RagChatJob, job)
            keys = [_key(row.channel_id, row.question_message_id, index) for index in range(MAX_QUESTION_IMAGES)]
        store = FileMobileImageStore(self.tmp.name, min_free_bytes=0, sweep_seconds=60)
        paths = [store._path(key) for key in keys]
        for path in paths: path.write_bytes(b'private')
        os.utime(paths[0], (1, 1))
        return job, paths

    def test_unreserved_and_expired_keys_removed_foreign_preserved(self):
        job, paths = self.setup_images()
        foreign = Path(self.tmp.name) / ('f' * 64); foreign.write_bytes(b'other')
        counts = self.run_final()
        self.assertEqual((counts['known_mobile_image_jobs'], counts['known_mobile_image_keys']), (1, MAX_QUESTION_IMAGES))
        self.assertEqual(len(counts['known_mobile_image_root_fingerprint']), 64)
        self.assertTrue(all(not p.exists() for p in paths)); self.assertEqual(foreign.read_bytes(), b'other')
        with self.factory() as session: self.assertIsNone(session.get(RagChatJob, job))

    def test_other_epoch_binding_refuses_before_any_delete(self):
        job, paths = self.setup_images()
        with self.factory.begin() as session:
            row = session.get(RagChatJob, job); other = uuid4()
            session.add(RagChatJob(id=other, job_key=other.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch='b'*64, site='site', channel_id=row.channel_id,
                question_message_id=row.question_message_id))
        with self.assertRaises(RetirementOperationConflict): self.run_final()
        self.assertTrue(all(p.exists() for p in paths))

    def test_noop_delete_refuses_and_retry_succeeds(self):
        job, paths = self.setup_images()
        with patch.object(FileMobileImageStore, 'delete', return_value=None):
            with self.assertRaises(RetirementOperationConflict): self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob, job))
            self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))
        self.assertTrue(all(p.exists() for p in paths))
        self.run_final(); self.assertTrue(all(not p.exists() for p in paths))

    def test_sql_failure_after_unlink_can_retry(self):
        job, paths = self.setup_images()
        with patch('scr.DB.crud.retirement_sql_answering.remove_attributed_mobile_turns', side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError): self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob, job))
            self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))
        self.assertTrue(all(not p.exists() for p in paths))
        self.run_final()

    def test_wrong_root_refuses_before_deleting(self):
        from scr.integrations.assistant_mobile.question_image_erasure import erase_and_verify_file_images
        from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
        job, paths = self.setup_images()
        # Stage manifest and receipt using the same fixture, while substituting a mismatched root.
        def wrong_root(store, root, evidence):
            return erase_and_verify_file_images(store, root + '/wrong', evidence)
        with patch('scr.integrations.retirement_image_storage.erase_and_verify_file_images', side_effect=wrong_root):
            with self.assertRaises(RetirementOperationConflict): self.run_final()
        self.assertTrue(all(p.exists() for p in paths))
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob, job))
            self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))

    def test_shared_reservation_preflight_blocks_before_first_unlink(self):
        from scr.DB.models.question_image_reservation import QuestionImageReservation
        from scr.stores.access.retirement_coordinator import _run_cycle
        job, paths = self.setup_images()
        from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)
        with self.factory.begin() as session:
            row = session.get(RagChatJob, job)
            for owner in (self.owner, 'foreign@example.invalid'):
                session.add(QuestionImageReservation(id=uuid4(), site='site', owner_user_id=owner,
                    identity_epoch=self.epoch, channel_id=row.channel_id, message_id=row.question_message_id,
                    image_index=0, state='reserved'))
        store = FileMobileImageStore(self.tmp.name, min_free_bytes=0, sweep_seconds=60)
        with self.assertRaises(RetirementOperationConflict):
            _run_cycle(self.factory, reference='operation-123', original_store=None, image_store=store,
                image_root=self.tmp.name, semantic_root=self.tmp.name, checkpoint_store=None,
                retry_failed=False, barrier_token=self.token, trace_service=self.synthetic_trace, ports=create_erasure_ports())
        self.assertTrue(all(path.exists() for path in paths))

    def test_later_job_collision_preserves_all_earlier_files(self):
        first, first_paths = self.setup_images()
        second, second_paths = self.setup_images()
        with self.factory.begin() as session:
            row = session.get(RagChatJob, second)
            other = uuid4()
            session.add(RagChatJob(id=other, job_key=other.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch='b' * 64, site='site', channel_id=row.channel_id,
                question_message_id=row.question_message_id))
        with self.assertRaises(RetirementOperationConflict):
            self.run_final()
        self.assertTrue(all(path.exists() for path in first_paths + second_paths))
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob, first))
            self.assertIsNone(session.get(RetirementSQLReceipt, 'operation-123'))
