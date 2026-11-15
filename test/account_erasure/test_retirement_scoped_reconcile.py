"""Retirement repairs only ready tombstones belonging to its verified epoch."""
from uuid import uuid4
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion, RagLibraryJob
from scr.stores.access.retirement_library_worker import run_retirement_cleanup_batch
import unittest
import test_retirement_library_worker as fixtures


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ScopedLibraryWorkerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.factory, self.owner, self.epoch = self.fixture.factory, self.fixture.owner, self.fixture.epoch
        self.args, self.ack = self.fixture.args, self.fixture.ack
    def test_empty_and_interrupted_tombstones_are_repaired_without_touching_legacy(self):
        empty, recovered, foreign, legacy = (uuid4() for _ in range(4))
        version = uuid4()
        with self.factory.begin() as session:
            for ident, owner, epoch in ((empty, self.owner, self.epoch), (recovered, self.owner, self.epoch),
                                         (foreign, 'other@example.com', self.epoch), (legacy, self.owner, None)):
                session.add(RagLibraryResource(id=ident, scope='private', owner_user_id=owner,
                    owner_identity_epoch=epoch, course_ref='course', title='resource',
                    publication_state='deletion_pending', created_by_user_id=owner))
            session.add(RagLibraryVersion(id=version, resource_id=recovered, version_number=1,
                state='deleted', original_retention='private', index_profile='hybrid-v1', created_by_user_id=self.owner))
            session.add(RagLibraryJob(id=uuid4(), resource_id=recovered, version_id=version, kind='cleanup',
                state='completed', job_key=uuid4().hex, attempts=1, max_attempts=3, lease_fence=1))
        self.ack()
        result = run_retirement_cleanup_batch(self.factory, **self.args)
        self.assertNotEqual(result.state, 'library_cleanup_pending')
        with self.factory() as session:
            for ident in (empty, recovered): self.assertEqual(session.get(RagLibraryResource, ident).publication_state, 'deleted')
            for ident in (foreign, legacy): self.assertEqual(session.get(RagLibraryResource, ident).publication_state, 'deletion_pending')
