"""Exercise worker isolation, shared originals and rollback recovery."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from datetime import UTC, datetime, timedelta
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from scr.DB.models.rag_library import RagLibraryJob
from scr.stores.access.retirement_library_worker import run_retirement_cleanup_batch
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_coordinator import _run_cycle
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.library.core import LibraryRepository
from scr.stores.library.worker import LibraryWorker
import test_retirement_library_worker as fixture


class RecoveryTests(unittest.TestCase):
    setUp = fixture.ScopedLibraryWorkerTests.setUp
    seed = fixture.ScopedLibraryWorkerTests.seed
    ack = fixture.ScopedLibraryWorkerTests.ack

    def test_shared_bytes_remain_when_other_owner_references_them(self):
        _, _, path, _ = self.seed(owner='other@example.com', epoch=self.epoch)
        _, version, _, _ = self.seed(epoch=self.epoch, shared_path=path)
        self.ack()
        run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertTrue((self.originals.root/path).exists())
        self.assertEqual(self.qdrant.deleted, [version])

    def test_rollback_after_unlink_retries_with_fence_intact(self):
        _, version, path, _ = self.seed(epoch=self.epoch)
        self.ack()
        complete = LibraryRepository.complete_job
        calls = []
        def fail_once(repository, **kwargs):
            calls.append(1)
            if len(calls) == 1: raise OperationalError('failed', {}, RuntimeError('outage'))
            return complete(repository, **kwargs)
        with patch.object(LibraryRepository, 'complete_job', fail_once):
            self.assertEqual(run_retirement_cleanup_batch(self.factory, **self.args).state, 'library_cleanup_pending')
            self.assertFalse((self.originals.root/path).exists())
            with self.factory.begin() as session:
                job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version))
                job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            result = run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertNotEqual(result.state, 'complete')
        self.assertEqual(len(calls), 2)
        self.assertIsNone(self.barrier.acquire_worker(site='site', owner_user_id=self.owner, identity_epoch=self.epoch))

    def test_batch_limit_leaves_other_eligible_job_for_next_pass(self):
        first = self.seed(epoch=self.epoch)
        second = self.seed(epoch=self.epoch)
        self.ack()
        self.assertEqual(run_retirement_cleanup_batch(self.factory, limit=1, **self.args).state, 'library_cleanup_pending')
        self.assertEqual(sum((self.originals.root/item[2]).exists() for item in (first,second)), 1)
        run_retirement_cleanup_batch(self.factory, limit=1, **self.args)
        self.assertFalse(any((self.originals.root/item[2]).exists() for item in (first,second)))

    def test_deferred_and_leased_jobs_do_not_hide_ready_work(self):
        for state in ('pending', 'processing'):
            with self.subTest(state=state):
                delayed = self.seed(epoch=self.epoch)
                ready = self.seed(epoch=self.epoch)
                if state == 'pending': self.ack()
                with self.factory.begin() as session:
                    stage_retirement_library_cleanup(session, reference=self.args['reference'], library_data=LibraryLifecycleData())
                    older = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == delayed[1]))
                    newer = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == ready[1]))
                    older.id, newer.id = UUID(int=1 if state == 'pending' else 3), UUID(int=2 if state == 'pending' else 4)
                    older.state = state
                    older.available_at = datetime.now(UTC) + timedelta(hours=1)
                    if state == 'processing': older.lease_expires_at = datetime.now(UTC) + timedelta(hours=1)
                run_retirement_cleanup_batch(self.factory, limit=1, **self.args)
                self.assertTrue((self.originals.root/delayed[2]).exists())
                self.assertFalse((self.originals.root/ready[2]).exists())

    def test_closed_or_fake_barrier_rejected_before_database(self):
        from types import SimpleNamespace
        for token in (SimpleNamespace(fd=1, retirement_reference='operation-123'), _Lock(None)):
            with self.subTest(token=token), patch('scr.stores.access.retirement_cycle_library.run_retirement_upload_recovery') as effect:
                with self.assertRaises(RetirementOperationConflict):
                    _run_cycle(lambda: self.fail('database touched'), reference='operation-123', original_store=None,
                        image_store=None, image_root='', semantic_root='', retry_failed=False, checkpoint_store=None,
                        barrier_token=token, ports=self.args['ports'])
                effect.assert_not_called()

    def test_allowlist_kind_cannot_claim_other_kinds(self):
        resource, version, _, _ = self.seed(epoch=self.epoch)
        index, cleanup, lms = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as session:
            for job_id, kind in ((index, 'index'), (cleanup, 'cleanup')):
                session.add(RagLibraryJob(id=job_id, resource_id=resource, version_id=version, kind=kind,
                    state='pending', job_key=uuid4().hex, attempts=0, max_attempts=3, lease_fence=0))
            session.add(RagLibraryJob(id=lms, resource_id=None, version_id=None, kind='lms_sync',
                state='pending', job_key=uuid4().hex, attempts=0, max_attempts=3, lease_fence=0))
        for job_id, kind in ((index, 'cleanup'), (cleanup, 'index'), (lms, 'cleanup')):
            worker = LibraryWorker(session_factory=self.factory, pipeline=None, originals=self.originals,
                hybrid_qdrant=self.qdrant, **({'allowed_cleanup_job_ids': frozenset({job_id})} if kind == 'cleanup'
                                       else {'allowed_job_ids': frozenset({job_id})}))
            self.assertEqual(worker.run_once().outcome, 'idle')
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryJob, index).state, 'pending')
            self.assertEqual(session.get(RagLibraryJob, cleanup).state, 'pending')
            self.assertEqual(session.get(RagLibraryJob, lms).state, 'pending')
