"""Real cleanup worker/storage over SQLite; Qdrant is an in-memory fake."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion, RagLibrarySearchLease
from scr.stores.library.core import LibraryRepository
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker


class FakeQdrant:
    def __init__(self): self.deleted = []
    def delete_version(self, *, collection_name, version_id): self.deleted.append((collection_name, version_id))


class CleanupRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + str(Path(self.tmp.name) / 'db.sqlite'))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(connection, _):
            connection.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
        for cls in (RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
            cls.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.store = LibraryOriginalStore(Path(self.tmp.name) / 'originals')
        self.qdrant = FakeQdrant()
        self.worker = LibraryWorker(session_factory=self.factory, pipeline=None, originals=self.store,
                                    hybrid_qdrant=self.qdrant, lease_seconds=300)

    def seed(self, *, owner, shared_path=None, state='deletion_pending', job=True):
        rid, vid, jid = uuid4(), uuid4(), uuid4()
        if shared_path is None:
            path, _ = self.store.write_private_original(resource_id=rid, version_id=vid,
                                                        filename='sample.txt', content=b'synthetic')
        else: path = shared_path
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=rid, scope='private', owner_user_id=owner,
                course_ref='course', title='synthetic', created_by_user_id=owner,
                publication_state='deletion_pending' if job else 'draft'))
            session.add(RagLibraryVersion(id=vid, resource_id=rid, version_number=1, state=state,
                original_relative_path=path, original_retention='private', index_profile='hybrid-v1',
                created_by_user_id=owner))
            if job:
                session.add(RagLibraryJob(id=jid, resource_id=rid, version_id=vid, kind='cleanup',
                    state='pending', job_key=uuid4().hex, attempts=0, max_attempts=3, lease_fence=0))
        return rid, vid, jid, path

    def test_failure_after_unlink_retries_and_preserves_other_owner(self):
        rid, vid, jid, path = self.seed(owner='one@example.invalid')
        _, _, _, other = self.seed(owner='two@example.invalid', state='active', job=False)
        original = LibraryRepository.complete_job
        calls = []
        def fail_once(repo, **kwargs):
            calls.append(1)
            if len(calls) == 1: raise OperationalError('synthetic', {}, RuntimeError('failure'))
            return original(repo, **kwargs)
        with patch.object(LibraryRepository, 'complete_job', fail_once):
            self.assertEqual(self.worker.run_once().outcome, 'failed')
            self.assertFalse((self.store._root / path).exists())
            self.assertTrue((self.store._root / other).exists())
            with self.factory.begin() as session:
                job = session.get(RagLibraryJob, jid)
                self.assertEqual(job.state, 'pending')
                job.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            self.assertEqual(self.worker.run_once().outcome, 'completed')
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryJob, jid).state, 'completed')
            self.assertEqual(session.get(RagLibraryVersion, vid).state, 'deleted')
        self.assertEqual(len(self.qdrant.deleted), 2)
        self.assertTrue((self.store._root / other).exists())

    def test_active_shared_original_is_not_unlinked(self):
        _, _, _, shared = self.seed(owner='two@example.invalid', state='active', job=False)
        _, vid, jid, _ = self.seed(owner='one@example.invalid', shared_path=shared)
        self.assertEqual(self.worker.run_once().outcome, 'completed')
        self.assertTrue((self.store._root / shared).exists())
        with self.factory() as session:
            self.assertEqual(session.get(RagLibraryJob, jid).state, 'completed')
            self.assertEqual(session.get(RagLibraryVersion, vid).state, 'deleted')


if __name__ == '__main__': unittest.main()
