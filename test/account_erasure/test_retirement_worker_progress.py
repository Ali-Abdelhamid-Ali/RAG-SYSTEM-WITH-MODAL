"""Advance the retirement ledger using a real worker and temporary originals."""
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
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory
from scr.stores.library.worker import LibraryWorker


class _Qdrant:
    def __init__(self): self.deleted = []
    def delete_version(self, *, collection_name, version_id): self.deleted.append((collection_name, version_id))


class RetirementWorkerProgressTests(unittest.TestCase):
    def test_progress_waits_for_real_worker_and_original_removal(self):
        self._run_worker_case(include_legacy=False)

    def test_proven_original_removed_while_unbound_original_is_preserved(self):
        self._run_worker_case(include_legacy=True)

    def _run_worker_case(self, *, include_legacy):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        engine = create_engine("sqlite:///" + str(Path(tmp.name) / "db.sqlite"))
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (PrivateUploadReservation, IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, RagLibraryResource,
                      RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
            model.__table__.create(engine)
        factory = sessionmaker(engine)
        store, qdrant = LibraryOriginalStore(Path(tmp.name) / "originals"), _Qdrant()
        resource_id, version_id = uuid4(), uuid4()
        path, digest = store.write_private_original(resource_id=resource_id, version_id=version_id,
                                                filename="private.txt", content=b"synthetic private content")
        legacy_id, legacy_version = uuid4(), uuid4()
        if include_legacy:
            legacy_path, legacy_digest = store.write_private_original(resource_id=legacy_id,
                version_id=legacy_version, filename="unbound.txt", content=b"synthetic unbound private content")
        with factory.begin() as session:
            start_retirement(session, reference="operation-123", site="site",
                owner_user_id="student@example.com", identity_epoch="a" * 64)
            session.add(RagLibraryResource(id=resource_id, scope="private", owner_user_id="student@example.com",
                owner_identity_epoch="a" * 64, course_ref="course", title="private",
                publication_state="private", created_by_user_id="student@example.com"))
            session.add(RagLibraryVersion(id=version_id, resource_id=resource_id, version_number=1, state="staged",
                original_relative_path=path, original_digest=digest, original_retention="private", index_profile="hybrid-v1",
                created_by_user_id="student@example.com"))
        if include_legacy:
            with factory.begin() as session:
                session.add(RagLibraryResource(id=legacy_id, scope="private", owner_user_id="student@example.com",
                    owner_identity_epoch=None, course_ref="course", title="unbound",
                    publication_state="private", created_by_user_id="student@example.com"))
                session.add(RagLibraryVersion(id=legacy_version, resource_id=legacy_id, version_number=1,
                    state="staged", original_relative_path=legacy_path, original_digest=legacy_digest,
                    original_retention="private", index_profile="hybrid-v1", created_by_user_id="student@example.com"))
        semantic_root = str(Path(tmp.name) / "semantic")
        semantic = SemanticCheckpoint(semantic_root, "test")
        with checkpoint_scope(version_id, digest):
            semantic.write(["synthetic"], [[1.0, 2.0]])
        semantic_path = Path(semantic_root) / semantic_scope_directory(version_id, digest)
        self.assertTrue(semantic_path.is_dir())
        with factory.begin() as session:
            self.assertEqual(stage_retirement_library_cleanup(session, reference="operation-123", library_data=LibraryLifecycleData()), 1)
            self.assertEqual(advance_retirement_library(session, reference="operation-123", library_data=LibraryLifecycleData()), "cleaning")
        worker = LibraryWorker(session_factory=factory, pipeline=None, originals=store,
                               hybrid_qdrant=qdrant, lease_seconds=300, semantic_checkpoint_root=semantic_root)
        self.assertEqual(worker.run_once().outcome, "completed")
        self.assertFalse((store._root / path).exists())
        self.assertFalse(semantic_path.exists())
        self.assertEqual(len(qdrant.deleted), 1)
        with factory.begin() as session:
            expected = "library_jobs_completed"
            self.assertEqual(advance_retirement_library(session, reference="operation-123", library_data=LibraryLifecycleData()), expected)
            if include_legacy:
                self.assertTrue((store._root / legacy_path).is_file())
                self.assertEqual(session.get(RagLibraryResource, legacy_id).publication_state, "private")
                self.assertEqual(session.get(RagLibraryVersion, legacy_version).original_relative_path, legacy_path)
                subject = session.get(IdentityRetirementSubject, {"site":"site", "owner_user_id":"student@example.com"})
                self.assertEqual(subject.active_reference, "operation-123")
            self.assertIsNotNone(session.get(RagLibraryResource, resource_id))


if __name__ == "__main__": unittest.main()
