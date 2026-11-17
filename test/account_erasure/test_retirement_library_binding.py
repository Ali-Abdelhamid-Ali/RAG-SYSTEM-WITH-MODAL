"""Existing legacy private ownership, scoped to one fenced retirement."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
import unittest
from unittest.mock import patch
from sqlalchemy import select
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.stores.access.retirement_library_binding import bind_retirement_library_legacy
from scr.stores.access.retirement_library_worker import run_retirement_cleanup_batch
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.library.identity_binding import bind_unbound_private_resources
from test.account_erasure import test_retirement_library_worker as fixtures


class LegacyLibraryBindingTest(unittest.TestCase):
    def setUp(self):
        self.h = fixtures.ScopedLibraryWorkerTests(methodName='runTest')
        self.h.setUp(); self.addCleanup(self.h.doCleanups)
        self.reference = self.h.args['reference']

    def test_scope_rollback_replay_and_real_cleanup(self):
        own, version, path, digest = self.h.seed(epoch=None)
        other, _, other_path, _ = self.h.seed(owner='other@example.com', epoch=None)
        old, _, old_path, _ = self.h.seed(epoch='b'*64)
        public, _, public_path, _ = self.h.seed(epoch=None)
        with self.h.factory.begin() as session:
            session.get(RagLibraryResource, public).scope = 'public'
        self.h.ack()
        token = self.h.barrier.acquire_retirement(reference=self.reference)
        self.addCleanup(token.close)
        with self.assertRaises(RuntimeError):
            with self.h.factory.begin() as session:
                self.assertEqual(bind_retirement_library_legacy(session, reference=self.reference, barrier_token=token, library_data=LibraryLifecycleData()), 1)
                raise RuntimeError('rollback')
        with self.h.factory() as session:
            self.assertIsNone(session.get(RagLibraryResource, own).owner_identity_epoch)
        with self.h.factory.begin() as session:
            self.assertEqual(bind_retirement_library_legacy(session, reference=self.reference, barrier_token=token, library_data=LibraryLifecycleData()), 1)
            self.assertEqual(bind_retirement_library_legacy(session, reference=self.reference, barrier_token=token, library_data=LibraryLifecycleData()), 0)
        token.close()
        result = run_retirement_cleanup_batch(self.h.factory, **self.h.args)
        self.assertEqual(result.state, 'checkpoint_store_pending')
        self.assertFalse((self.h.originals.root/path).exists())
        for remaining in (other_path, old_path, public_path):
            self.assertTrue((self.h.originals.root/remaining).exists())
        with self.h.factory() as session:
            self.assertIsNone(session.get(RagLibraryResource, other).owner_identity_epoch)
            self.assertEqual(session.get(RagLibraryResource, old).owner_identity_epoch, 'b'*64)
            self.assertIsNone(session.get(RagLibraryResource, public).owner_identity_epoch)

    def test_shared_original_is_preserved_for_other_owner(self):
        own, _, path, _ = self.h.seed(epoch=None)
        other, _, _, _ = self.h.seed(owner='other@example.com', epoch=None, shared_path=path)
        self.h.ack()
        self.assertEqual(run_retirement_cleanup_batch(self.h.factory, **self.h.args).state, 'checkpoint_store_pending')
        self.assertTrue((self.h.originals.root/path).exists())
        with self.h.factory() as session:
            self.assertEqual(session.get(RagLibraryResource, own).publication_state, 'deleted')
            self.assertEqual(session.get(RagLibraryResource, other).publication_state, 'private')

    def test_requires_revocation_and_live_barrier(self):
        own, _, _, _ = self.h.seed(epoch=None)
        token = self.h.barrier.acquire_retirement(reference=self.reference)
        self.addCleanup(token.close)
        with self.h.factory.begin() as session:
            with self.assertRaises(RetirementOperationConflict):
                bind_retirement_library_legacy(session, reference=self.reference, barrier_token=token, library_data=LibraryLifecycleData())
        self.h.ack(); token.close()
        with self.h.factory.begin() as session:
            with self.assertRaises(RetirementOperationConflict):
                bind_retirement_library_legacy(session, reference=self.reference, barrier_token=token, library_data=LibraryLifecycleData())
        with self.h.factory() as session:
            self.assertIsNone(session.get(RagLibraryResource, own).owner_identity_epoch)

    def test_staging_failure_rolls_back_binding_and_retry_cleans(self):
        own, version, path, _ = self.h.seed(epoch=None)
        self.h.ack()
        with patch('scr.stores.access.retirement_cycle_library.stage_retirement_library_cleanup',
                   side_effect=ValueError('synthetic staging failure')):
            with self.assertRaises(ValueError):
                run_retirement_cleanup_batch(self.h.factory, **self.h.args)
        with self.h.factory() as session:
            self.assertIsNone(session.get(RagLibraryResource, own).owner_identity_epoch)
        self.assertTrue((self.h.originals.root/path).exists())
        self.assertEqual(run_retirement_cleanup_batch(self.h.factory, **self.h.args).state, 'checkpoint_store_pending')
        self.assertFalse((self.h.originals.root/path).exists())

    def test_previously_advanced_operation_returns_to_cleanup(self):
        own, _, path, _ = self.h.seed(epoch=None)
        self.h.ack()
        with self.h.factory.begin() as session:
            session.get(IdentityRetirementOperation, self.reference).state = 'semantic_swept'
        self.assertEqual(run_retirement_cleanup_batch(self.h.factory, **self.h.args).state, 'checkpoint_store_pending')
        self.assertFalse((self.h.originals.root/path).exists())
        with self.h.factory() as session:
            self.assertEqual(session.get(RagLibraryResource, own).publication_state, 'deleted')

    def test_advanced_retry_does_not_restage_without_legacy(self):
        self.h.ack()
        for state in ('library_jobs_completed', 'semantic_swept', 'known_checkpoints_swept'):
            with self.subTest(state=state):
                with self.h.factory.begin() as session:
                    session.get(IdentityRetirementOperation, self.reference).state = state
                with patch('scr.stores.access.retirement_cycle_library.stage_retirement_library_cleanup') as stage:
                    args = dict(self.h.args, retry_failed=True)
                    result = run_retirement_cleanup_batch(self.h.factory, **args)
                    self.assertEqual(result.state, 'checkpoint_store_pending')
                    stage.assert_not_called()

    def test_advanced_retry_stages_newly_bound_legacy(self):
        own, _, path, _ = self.h.seed(epoch=None)
        self.h.ack()
        with self.h.factory.begin() as session:
            session.get(IdentityRetirementOperation, self.reference).state = 'semantic_swept'
        self.assertEqual(run_retirement_cleanup_batch(self.h.factory, **dict(self.h.args, retry_failed=True)).state,
                         'checkpoint_store_pending')
        self.assertFalse((self.h.originals.root/path).exists())
        with self.h.factory() as session:
            self.assertEqual(session.get(RagLibraryResource, own).publication_state, 'deleted')

    def test_binding_does_not_relabel_sql_collation_alias(self):
        own, _, _, _ = self.h.seed(epoch=None)
        alias, _, _, _ = self.h.seed(owner=self.h.owner.upper(), epoch=None)
        connection = self.h.engine.raw_connection()
        try:
            connection.driver_connection.create_collation('utf8mb4_unicode_ci',
                lambda a,b: (a.casefold()>b.casefold())-(a.casefold()<b.casefold()))
        finally:
            connection.close()
        with self.h.factory.begin() as session:
            self.assertEqual(bind_unbound_private_resources(session, owner_user_id=self.h.owner,
                                                            identity_epoch=self.h.epoch), 1)
        with self.h.factory() as session:
            self.assertEqual(session.get(RagLibraryResource, own).owner_identity_epoch, self.h.epoch)
            self.assertIsNone(session.get(RagLibraryResource, alias).owner_identity_epoch)

    def test_invalid_epoch_rejected(self):
        with self.h.factory.begin() as session:
            for epoch in ('', 'x'*64, None):
                with self.assertRaises(ValueError):
                    bind_unbound_private_resources(session, owner_user_id=self.h.owner, identity_epoch=epoch)


if __name__ == '__main__': unittest.main()
