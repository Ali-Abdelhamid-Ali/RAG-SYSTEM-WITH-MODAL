"""Local file → retirement worker → semantic sweep, without SQL purge."""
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
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion, RagLibrarySearchLease
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import LibraryApiService
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint, checkpoint_scope, semantic_scope_directory
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker


class _Qdrant:
    def __init__(self): self.deleted = []
    def delete_version(self, *, collection_name, version_id): self.deleted.append(version_id)


class PrivateUploadRetirementFlowTests(unittest.TestCase):
    def test_file_jobs_and_semantic_scope_complete_without_sql_purge(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine("sqlite:///" + str(Path(tmp) / "db.sqlite"))
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, "connect")
            def collation(connection, _record):
                connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                          RetirementSemanticReceipt, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
                model.__table__.create(engine)
            factory = sessionmaker(engine, expire_on_commit=False)
            store = LibraryOriginalStore(Path(tmp) / "originals")
            store.root.mkdir()
            owner, resource = "student@example.com", uuid4()
            other, shared = uuid4(), uuid4()
            with factory.begin() as session:
                for rid, scope, user in ((resource, "private", owner), (other, "private", "other@example.com"),
                                         (shared, "public", "teacher@example.com")):
                    session.add(RagLibraryResource(id=rid, scope=scope, owner_user_id=user if scope == "private" else None,
                        owner_identity_epoch="a" * 64 if rid == resource else "b" * 64,
                        course_ref="course", title="material", publication_state="private" if scope == "private" else "published",
                        created_by_user_id=user))
            actor = LibraryActor(owner_user_id=owner, roles=frozenset(), allowed_course_refs=frozenset({"course"}),
                                 identity_epoch="a" * 64)
            service = LibraryApiService(IsolatedLibraryRuntime(factory, None, store, "site", lambda _owner: "a" * 64))
            accepted = service.stage_file(actor=actor, scope="private", course_ref="course", chapter_ref=None,
                title=None, filename="private.txt", content_type="text/plain", content=b"private",
                idempotency_key="upload-request-123", resource_id=resource)
            with factory() as session:
                version = session.get(RagLibraryVersion, accepted.version_id)
                path, digest = version.original_relative_path, version.original_digest
            semantic_root = str(Path(tmp) / "semantic")
            checkpoint = SemanticCheckpoint(semantic_root, "profile")
            with checkpoint_scope(accepted.version_id, digest): checkpoint.write(["private"], [[1.0]])
            with factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site", owner_user_id=owner,
                                 identity_epoch="a" * 64)
            self.assertEqual(run_retirement_upload_recovery(factory, reference="operation-123", original_store=store, library_data=LibraryLifecycleData()), 0)
            with factory.begin() as session:
                self.assertEqual(stage_retirement_library_cleanup(session, reference="operation-123", library_data=LibraryLifecycleData()), 1)
                self.assertEqual(advance_retirement_library(session, reference="operation-123", library_data=LibraryLifecycleData()), "cleaning")
            qdrant = _Qdrant()
            worker = LibraryWorker(session_factory=factory, pipeline=None, originals=store,
                                   hybrid_qdrant=qdrant, semantic_checkpoint_root=semantic_root)
            self.assertEqual(worker.run_once().outcome, "completed")
            self.assertFalse((store.root / path).exists())
            self.assertFalse((Path(semantic_root) / semantic_scope_directory(accepted.version_id, digest)).exists())
            with factory.begin() as session:
                self.assertEqual(advance_retirement_library(session, reference="operation-123", library_data=LibraryLifecycleData()), "library_jobs_completed")
            self.assertEqual(run_retirement_semantic_sweep(factory, reference="operation-123", root=semantic_root, library_data=LibraryLifecycleData()),
                             "semantic_swept")
            with factory() as session:
                self.assertEqual(session.get(IdentityRetirementOperation, "operation-123").state, "semantic_swept")
                self.assertIsNotNone(session.get(RagLibraryResource, resource))
                self.assertEqual(session.get(RagLibraryResource, other).publication_state, "private")
                self.assertEqual(session.get(RagLibraryResource, shared).publication_state, "published")
            self.assertEqual(qdrant.deleted, [accepted.version_id])


if __name__ == "__main__": unittest.main()
