"""Durable retirement identity and cleanup queue integration on SQLite."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from pathlib import Path
from datetime import UTC, datetime, timedelta
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement, release_retirement_subject


class RetirementOperationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (PrivateUploadReservation, IdentityRetirementOperation, IdentityRetirementSubject, RetirementCompletion, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.subject = dict(reference="operation-123", site="site", owner_user_id="student@example.com", identity_epoch="a" * 64)

    def add_resource(self, session, *, owner="student@example.com", epoch="a" * 64, scope="private"):
        resource = RagLibraryResource(id=uuid4(), scope=scope, owner_user_id=owner if scope == "private" else None,
            course_ref="course", title="material", publication_state="private" if scope == "private" else "published",
            created_by_user_id=owner, owner_identity_epoch=epoch)
        version = RagLibraryVersion(id=uuid4(), resource_id=resource.id, version_number=1, state="staged",
            original_retention="private" if scope == "private" else "academic_ephemeral",
            created_by_user_id=owner, index_profile="hybrid-v1")
        session.add_all([resource, version])
        return resource.id, version.id

    def test_replay_and_conflicting_reference_or_identity(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
        with self.factory.begin() as session:
            self.assertEqual(start_retirement(session, **self.subject).state, "accepted")
            for change in ({"identity_epoch": "b" * 64}, {"reference": "operation-456"}):
                with self.assertRaises(RetirementOperationConflict): start_retirement(session, **(self.subject | change))

    def test_completion_release_keeps_history_and_allows_new_epoch(self):
        with self.factory.begin() as session:
            row = start_retirement(session, **self.subject)
            with self.assertRaises(RetirementOperationConflict):
                release_retirement_subject(session, reference=row.reference)
            # Simulate a proven terminal result; no production transition exists yet.
            row.state = "complete"
            session.flush()
            release_retirement_subject(session, reference=row.reference)
        with self.factory.begin() as session:
            new = start_retirement(session, **(self.subject | {"reference": "operation-456", "identity_epoch": "b" * 64}))
            self.assertEqual(new.identity_epoch, "b" * 64)
            self.assertEqual(session.scalar(select(func.count()).select_from(IdentityRetirementOperation)), 2)
            with self.assertRaises(RetirementOperationConflict):
                start_retirement(session, **(self.subject | {"identity_epoch": "b" * 64}))

    def test_deleted_unbound_legacy_tombstone_does_not_block(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            resource, version = self.add_resource(session, epoch=None)
            session.flush()
            session.get(RagLibraryResource, resource).publication_state = "deleted"
            session.get(RagLibraryVersion, version).state = "deleted"
        with self.factory.begin() as session:
            self.assertEqual(stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), 0)
            self.assertEqual(session.get(IdentityRetirementOperation, self.subject["reference"]).state, "cleaning")

    def test_stages_existing_cleanup_and_retries_failed_job(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            target, version = self.add_resource(session)
            other, _ = self.add_resource(session, owner="other@example.com")
            shared, _ = self.add_resource(session, scope="public")
            new_account, _ = self.add_resource(session, epoch="b" * 64)
        with self.factory.begin() as session:
            self.assertEqual(stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), 1)
        with self.factory.begin() as session:
            job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version, RagLibraryJob.kind == "cleanup"))
            self.assertEqual(job.state, "pending")
            job.state = "failed"
            old_fence = job.lease_fence
        with self.factory.begin() as session:
            self.assertEqual(stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), 1)
            job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version, RagLibraryJob.kind == "cleanup"))
            self.assertEqual(job.state, "pending")
            self.assertGreater(job.lease_fence, old_fence)
            self.assertEqual(session.scalar(select(func.count()).select_from(RagLibraryJob)), 1)
            self.assertEqual(session.get(RagLibraryResource, target).publication_state, "deletion_pending")
            self.assertEqual(session.get(RagLibraryResource, other).publication_state, "private")
            self.assertEqual(session.get(RagLibraryResource, shared).publication_state, "published")
            self.assertEqual(session.get(RagLibraryResource, new_account).publication_state, "private")

    def test_inflight_index_is_fenced_and_cleanup_deferred(self):
        deadline = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            resource, version = self.add_resource(session)
            session.add(RagLibraryJob(id=uuid4(), job_key="index-key", resource_id=resource, version_id=version,
                kind="index", state="processing", lease_fence=4, lease_expires_at=deadline))
        with self.factory.begin() as session:
            stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData())
            index = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == "index"))
            cleanup = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == "cleanup"))
            self.assertNotEqual(index.state, "processing")
            self.assertGreater(index.lease_fence, 4)
            self.assertGreaterEqual(cleanup.available_at, deadline + timedelta(seconds=30))

    def test_rollback_after_start_keeps_no_operation_or_subject(self):
        with self.factory() as session:
            start_retirement(session, **self.subject)
            session.rollback()
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(IdentityRetirementOperation)), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(IdentityRetirementSubject)), 0)

    def test_rollback_after_staging_restores_operation_and_library(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            resource, version = self.add_resource(session)
        with self.factory() as session:
            stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData())
            session.rollback()
        with self.factory() as session:
            self.assertEqual(session.get(IdentityRetirementOperation, self.subject["reference"]).state, "accepted")
            self.assertEqual(session.get(RagLibraryResource, resource).publication_state, "private")
            self.assertEqual(session.get(RagLibraryVersion, version).state, "staged")
            self.assertEqual(session.scalar(select(func.count()).select_from(RagLibraryJob)), 0)

    def test_unbound_legacy_resource_is_not_staged(self):
        with self.factory.begin() as session:
            start_retirement(session, **self.subject)
            legacy, version = self.add_resource(session, epoch=None)
        with self.factory.begin() as session:
            self.assertEqual(stage_retirement_library_cleanup(session, reference=self.subject["reference"], library_data=LibraryLifecycleData()), 0)
            self.assertEqual(session.get(RagLibraryResource, legacy).publication_state, "private")
            self.assertEqual(session.get(RagLibraryVersion, version).state, "staged")
            self.assertEqual(session.scalar(select(func.count()).select_from(RagLibraryJob)), 0)


if __name__ == "__main__": unittest.main()
