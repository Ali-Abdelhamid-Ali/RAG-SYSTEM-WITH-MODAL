"""Historical semantic sweep proves ownership and records only successful deletion."""
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_semantic_sweep import sweep_retired_semantic_version
from scr.stores.access.retirement_semantic_progress import advance_retirement_semantic
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory


class RetirementSemanticSweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (PrivateUploadReservation, IdentityRetirementOperation, RetirementCompletion, RagLibraryResource, RagLibraryVersion, RagLibraryJob,
                      RagLibrarySearchLease, RetirementSemanticReceipt):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.resource, self.version = uuid4(), uuid4()
        self.root = str(Path(self.tmp.name) / "semantic")
        checkpoint = SemanticCheckpoint(self.root, "profile")
        with checkpoint_scope(self.version, "a" * 64): checkpoint.write(["private"], [[1.0]])
        with self.factory.begin() as session:
            session.add(IdentityRetirementOperation(reference="operation-123", site="site",
                owner_user_id="student@example.com", identity_epoch="b" * 64, state="library_jobs_completed"))
            session.add(RagLibraryResource(id=self.resource, scope="private", owner_user_id="student@example.com",
                owner_identity_epoch="b" * 64, course_ref="course", title="private", publication_state="deleted",
                created_by_user_id="student@example.com"))
            session.add(RagLibraryVersion(id=self.version, resource_id=self.resource, version_number=1, state="deleted",
                original_digest="a" * 64, original_retention="private", created_by_user_id="student@example.com"))
            session.add(RagLibraryJob(id=uuid4(), job_key="cleanup", kind="cleanup", state="completed",
                resource_id=self.resource, version_id=self.version))

    def sweep(self):
        sweep_retired_semantic_version(self.factory, reference="operation-123", version_id=self.version, root=self.root, library_data=LibraryLifecycleData())

    def test_sweep_removes_target_and_records_idempotent_receipt(self):
        self.sweep()
        self.sweep()
        self.assertFalse((Path(self.root) / semantic_scope_directory(self.version, "a" * 64)).exists())
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetirementSemanticReceipt, ("operation-123", self.version)))

    def test_progress_waits_for_all_receipts_and_rechecks_root(self):
        with self.factory.begin() as session:
            self.assertEqual(advance_retirement_semantic(session, reference="operation-123", root=self.root, library_data=LibraryLifecycleData()),
                             "library_jobs_completed")
        self.sweep()
        with self.factory.begin() as session:
            self.assertEqual(advance_retirement_semantic(session, reference="operation-123", root=self.root, library_data=LibraryLifecycleData()),
                             "semantic_swept")
        other_root = str(Path(self.tmp.name) / "other-root")
        Path(other_root).mkdir()
        with self.factory.begin() as session:
            self.assertEqual(advance_retirement_semantic(session, reference="operation-123", root=other_root, library_data=LibraryLifecycleData()),
                             "library_jobs_completed")

    def test_legacy_versions_require_independent_reconciliation(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).owner_identity_epoch = None
        with self.factory.begin() as session:
            self.assertEqual(advance_retirement_semantic(session, reference="operation-123", root=self.root, library_data=LibraryLifecycleData()),
                             "library_jobs_completed")

    def test_runner_resumes_completed_sweep_without_duplicate_receipt(self):
        self.assertEqual(run_retirement_semantic_sweep(self.factory, reference="operation-123", root=self.root, library_data=LibraryLifecycleData()),
                         "semantic_swept")
        self.assertEqual(run_retirement_semantic_sweep(self.factory, reference="operation-123", root=self.root, library_data=LibraryLifecycleData()),
                         "semantic_swept")
        with self.factory() as session:
            self.assertEqual(len(session.query(RetirementSemanticReceipt).all()), 1)

    def test_wrong_epoch_cannot_remove_or_record(self):
        with self.factory.begin() as session:
            session.get(RagLibraryResource, self.resource).owner_identity_epoch = "c" * 64
        with self.assertRaises(RetirementOperationConflict): self.sweep()
        self.assertTrue((Path(self.root) / semantic_scope_directory(self.version, "a" * 64)).exists())
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementSemanticReceipt, ("operation-123", self.version)))

    def test_failed_cleanup_cannot_produce_receipt(self):
        with self.factory.begin() as session:
            job = session.query(RagLibraryJob).one()
            job.state = "failed"
        with self.assertRaises(RetirementOperationConflict): self.sweep()
        self.assertTrue((Path(self.root) / semantic_scope_directory(self.version, "a" * 64)).exists())


if __name__ == "__main__": unittest.main()
