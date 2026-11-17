"""Exercise the private upload path and crash compensation over real storage."""
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import LibraryApiService
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.library.contracts import LibraryActor, LibraryAccessDenied
from scr.stores.library.core import LibraryRepository
from scr.stores.library.private_upload_reservation import private_upload_writer
from scr.stores.library.storage import LibraryOriginalStore


class PrivateUploadApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                      RagLibraryResource, RagLibraryVersion, RagLibraryJob):
            model.__table__.create(engine)
        self.factory = sessionmaker(engine, expire_on_commit=False)
        self.store = LibraryOriginalStore(Path(self.tmp.name) / "originals")
        self.store.root.mkdir()
        self.resource = uuid4()
        self.actor = LibraryActor(owner_user_id="student@example.com", roles=frozenset(),
                                  allowed_course_refs=frozenset({"course"}), identity_epoch="a" * 64)
        with self.factory.begin() as session:
            session.add(RagLibraryResource(id=self.resource, scope="private", owner_user_id=self.actor.owner_user_id,
                owner_identity_epoch=self.actor.identity_epoch, course_ref="course", title="private",
                publication_state="private", created_by_user_id=self.actor.owner_user_id))
        runtime = IsolatedLibraryRuntime(session_factory=self.factory, identity_resolver=None,
                                         original_store=self.store, site="site", account_epoch_resolver=lambda _owner: "a" * 64)
        self.service = LibraryApiService(runtime)

    def upload(self):
        return self.service.stage_file(actor=self.actor, scope="private", course_ref="course", chapter_ref=None,
            title=None, filename="private.txt", content_type="text/plain", content=b"private content",
            idempotency_key="upload-request-123", resource_id=self.resource)

    def test_success_commits_reservation_with_version_and_file(self):
        accepted = self.upload()
        with self.factory() as session:
            row = session.get(PrivateUploadReservation, accepted.version_id)
            version = session.get(RagLibraryVersion, accepted.version_id)
            self.assertEqual(row.state, "attached")
            self.assertEqual(version.original_relative_path, row.relative_path)
            self.assertTrue((self.store.root / row.relative_path).is_file())

    def test_failure_after_write_recovers_reserved_orphan(self):
        with patch.object(LibraryRepository, "stage_source_version", side_effect=RuntimeError("after fsync")):
            with self.assertRaisesRegex(RuntimeError, "after fsync"):
                self.upload()
        with self.factory() as session:
            row = session.scalar(select(PrivateUploadReservation))
            self.assertEqual(row.state, "cleaned")
            self.assertFalse((self.store.root / row.relative_path).exists())

    def test_epoch_change_after_reservation_refuses_write_and_recovers(self):
        calls = []
        def resolver(_owner):
            calls.append(True)
            return "a" * 64 if len(calls) == 1 else "b" * 64
        self.service._runtime = IsolatedLibraryRuntime(self.factory, None, self.store, "site", resolver)
        with self.assertRaises(LibraryAccessDenied): self.upload()
        with self.factory() as session:
            row = session.scalar(select(PrivateUploadReservation))
            self.assertEqual(row.state, "cleaned")
            self.assertFalse((self.store.root / row.relative_path).exists())

    def test_retirement_between_reservation_and_write_blocks_bytes(self):
        @contextmanager
        def retire_before_writer(*args, **kwargs):
            with self.factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site",
                                 owner_user_id=self.actor.owner_user_id, identity_epoch=self.actor.identity_epoch)
            with private_upload_writer(*args, **kwargs) as result:
                yield result
        with patch("scr.integrations.library_api.private_upload_writer", retire_before_writer):
            with self.assertRaises(RetirementOperationConflict): self.upload()
        with self.factory() as session:
            row = session.scalar(select(PrivateUploadReservation))
            self.assertEqual(row.state, "writing")
            self.assertFalse((self.store.root / row.relative_path).exists())


if __name__ == "__main__": unittest.main()
