from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
"""Cleanup allowlist uses exact owner despite a case-insensitive SQL match."""
import unittest
from sqlalchemy import event, select
import test_retirement_library_worker as fixture
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_library_reconcile import reconcile_retirement_resources
from scr.stores.access.retirement_library_worker import _eligible_jobs


class ExactWorkerTests(unittest.TestCase):
    setUp = fixture.ScopedLibraryWorkerTests.setUp
    seed = fixture.ScopedLibraryWorkerTests.seed
    ack = fixture.ScopedLibraryWorkerTests.ack

    def test_selection_rejects_alias_with_same_epoch(self):
        _, own_version, _, _ = self.seed(epoch=self.epoch, pending=True)
        _, alias_version, path, _ = self.seed(owner=self.owner.upper(), epoch=self.epoch, pending=True)
        self.ack()
        @event.listens_for(self.engine, 'before_cursor_execute', retval=True)
        def casefold_owner(connection, cursor, statement, parameters, context, executemany):
            return statement.replace('rag_library_resources.owner_user_id = ?',
                                     'rag_library_resources.owner_user_id = ? COLLATE NOCASE'), parameters
        with self.factory.begin() as session:
            rows = list(session.scalars(select(RagLibraryJob)))
            own = next(row.id for row in rows if row.version_id == own_version)
            alias = next(row.id for row in rows if row.version_id == alias_version)
            selected = _eligible_jobs(session, 'operation-123', 100, LibraryLifecycleData())
            self.assertEqual(selected, (own,))
            self.assertNotIn(alias, selected)
        self.assertTrue((self.originals.root / path).exists())

    def test_reconcile_does_not_mutate_alias_tombstone(self):
        resource, version, path, _ = self.seed(owner=self.owner.upper(), epoch=self.epoch)
        self.ack()
        with self.factory.begin() as session:
            session.get(RagLibraryResource, resource).publication_state = 'deletion_pending'
            session.get(RagLibraryVersion, version).state = 'deleted'
        @event.listens_for(self.engine, 'before_cursor_execute', retval=True)
        def casefold_owner(connection, cursor, statement, parameters, context, executemany):
            return statement.replace('rag_library_resources.owner_user_id = ?',
                                     'rag_library_resources.owner_user_id = ? COLLATE NOCASE'), parameters
        self.assertEqual(reconcile_retirement_resources(self.factory, reference='operation-123', limit=100, library_data=LibraryLifecycleData()), 0)
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryResource, resource).publication_state, 'deletion_pending')
        self.assertTrue((self.originals.root / path).exists())
