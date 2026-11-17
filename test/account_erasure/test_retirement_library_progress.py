"""Library progress advances only on durable cleanup receipts, never on failures."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library


class LibraryProgressTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (PrivateUploadReservation, IdentityRetirementOperation, RetirementCompletion, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.resource, self.version, self.job = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as session:
            session.add(IdentityRetirementOperation(reference="operation-123", site="site",
                owner_user_id="student@example.com", identity_epoch="a" * 64, state="cleaning"))
            session.add(RagLibraryResource(id=self.resource, scope="private", owner_user_id="student@example.com",
                owner_identity_epoch="a" * 64, course_ref="course", title="private",
                publication_state="deletion_pending", created_by_user_id="student@example.com"))
            session.add(RagLibraryVersion(id=self.version, resource_id=self.resource, version_number=1,
                state="deletion_pending", original_retention="private", created_by_user_id="student@example.com"))
            session.add(RagLibraryJob(id=self.job, job_key="cleanup-key", kind="cleanup", state="pending",
                resource_id=self.resource, version_id=self.version))

    def advance(self, session):
        return advance_retirement_library(session, reference="operation-123", library_data=LibraryLifecycleData())

    def test_pending_processing_and_failed_never_advance_or_purge(self):
        for state in ("pending", "processing", "failed"):
            with self.subTest(state=state), self.factory.begin() as session:
                session.get(RagLibraryJob, self.job).state = state
                self.assertEqual(self.advance(session), "cleaning")
                self.assertIsNotNone(session.get(RagLibraryResource, self.resource))
                self.assertIsNotNone(session.get(RagLibraryVersion, self.version))

    def test_receipt_and_tombstone_are_both_required_and_rechecked(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).publication_state = "deleted"
            session.get(RagLibraryVersion, self.version).state = "deleted"
            self.assertEqual(self.advance(session), "cleaning")
            session.get(RagLibraryJob, self.job).state = "completed"
            session.flush()
            self.assertEqual(self.advance(session), "library_jobs_completed")
        with self.factory.begin() as session:
            session.get(RagLibraryVersion, self.version).original_relative_path = "private/stale"
            session.flush()
            self.assertEqual(self.advance(session), "cleaning")

    def test_inflight_index_prevents_advancement_even_with_cleanup_receipt(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).publication_state = "deleted"
            session.get(RagLibraryVersion, self.version).state = "deleted"
            session.get(RagLibraryJob, self.job).state = "completed"
            session.add(RagLibraryJob(id=uuid4(), job_key="inflight", kind="index", state="processing",
                resource_id=self.resource, version_id=self.version))
            session.flush()
            self.assertEqual(self.advance(session), "cleaning")

    def test_unknown_active_legacy_resource_does_not_block_proven_scope(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).publication_state = "deleted"
            session.get(RagLibraryVersion, self.version).state = "deleted"
            session.get(RagLibraryJob, self.job).state = "completed"
            session.add(RagLibraryResource(id=uuid4(), scope="private", owner_user_id="student@example.com",
                owner_identity_epoch=None, course_ref="course", title="legacy", publication_state="private",
                created_by_user_id="student@example.com"))
            session.flush()
            self.assertEqual(self.advance(session), "library_jobs_completed")

    def test_legacy_tombstone_and_jobs_remain_outside_proven_scope(self):
        with self.factory.begin() as session:
            resource = session.get(RagLibraryResource, self.resource)
            resource.owner_identity_epoch, resource.publication_state = None, "deleted"
            session.get(RagLibraryVersion, self.version).state = "deleted"
            session.delete(session.get(RagLibraryJob, self.job))
            session.flush()
            self.assertEqual(self.advance(session), "library_jobs_completed")
            session.add(RagLibraryJob(id=uuid4(), job_key="legacy-index", kind="index", state="pending",
                resource_id=self.resource, version_id=self.version))
            session.flush()
            self.assertEqual(self.advance(session), "library_jobs_completed")

    def test_completed_receipt_cannot_mask_failed_cleanup(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).publication_state = "deleted"
            session.get(RagLibraryVersion, self.version).state = "deleted"
            session.get(RagLibraryJob, self.job).state = "completed"
            session.add(RagLibraryJob(id=uuid4(), job_key="extra-failure", kind="cleanup", state="failed",
                resource_id=self.resource, version_id=self.version))
            session.flush()
            self.assertEqual(self.advance(session), "cleaning")


if __name__ == "__main__": unittest.main()
