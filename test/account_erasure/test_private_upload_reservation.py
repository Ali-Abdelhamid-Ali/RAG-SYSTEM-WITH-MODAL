"""Private original reservations persist across interrupted writers."""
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
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.library.private_upload_reservation import reserve_private_upload, private_upload_writer, recover_private_upload
from scr.stores.library.storage import LibraryOriginalStore


class PrivateUploadReservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation,
                      RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.store = LibraryOriginalStore(Path(self.tmp.name) / "originals")
        self.store.root.mkdir()
        self.resource, self.version = uuid4(), uuid4()
        self.path = self.store.relative_path_for(retention="private", resource_id=self.resource,
                                                 version_id=self.version, filename="private.txt")
        self.args = dict(site="site", owner_user_id="student@example.com", identity_epoch="a" * 64,
                         resource_id=self.resource, version_id=self.version, relative_path=self.path)

    def reserve(self):
        with self.factory.begin() as session:
            reserve_private_upload(session, **self.args)

    def retire(self):
        with self.factory.begin() as session:
            start_retirement(session, reference="operation-123", site="site",
                             owner_user_id="student@example.com", identity_epoch="a" * 64)

    def recover(self):
        recover_private_upload(self.factory, original_store=self.store, root=str(self.store.root),
                               reference="operation-123", version_id=self.version)

    def test_crash_before_write_is_recoverable_and_blocks_cleanup_until_resolved(self):
        self.reserve()
        self.reserve()
        self.retire()
        with self.factory.begin() as session:
            with self.assertRaisesRegex(RetirementOperationConflict, "recovery"):
                stage_retirement_library_cleanup(session, reference="operation-123", library_data=LibraryLifecycleData())
        self.assertEqual(run_retirement_upload_recovery(self.factory, reference="operation-123", original_store=self.store, library_data=LibraryLifecycleData()), 1)
        self.assertEqual(run_retirement_upload_recovery(self.factory, reference="operation-123", original_store=self.store, library_data=LibraryLifecycleData()), 0)
        with self.factory.begin() as session:
            self.assertEqual(session.get(PrivateUploadReservation, self.version).state, "cleaned")
            self.assertEqual(stage_retirement_library_cleanup(session, reference="operation-123", library_data=LibraryLifecycleData()), 0)

    def test_crash_after_fsync_is_recovered_without_touching_other_owner(self):
        self.reserve()
        other_res, other_ver = uuid4(), uuid4()
        other, _ = self.store.write_private_original(resource_id=other_res, version_id=other_ver,
                                                      filename="other.txt", content=b"other")
        with self.assertRaisesRegex(RuntimeError, "crash"):
            with private_upload_writer(self.factory, root=str(self.store.root), site="site",
                    owner_user_id="student@example.com", identity_epoch="a" * 64,
                    version_id=self.version, identity_resolver=lambda _owner: "a" * 64):
                self.store.write_private_original(resource_id=self.resource, version_id=self.version,
                                                  filename="private.txt", content=b"private")
                raise RuntimeError("crash")
        self.assertTrue((self.store.root / self.path).exists())
        self.retire()
        self.recover()
        self.assertFalse((self.store.root / self.path).exists())
        self.assertTrue((self.store.root / other).exists())

    def test_crash_before_rename_removes_fsynced_temporary_file(self):
        self.reserve()
        temporary_dir = self.store.root / "private" / str(self.resource) / str(self.version)
        temporary_dir.mkdir(parents=True)
        temporary = temporary_dir / ".library-crashed"
        with temporary.open("wb") as output:
            output.write(b"private bytes before rename")
            output.flush()
            import os
            os.fsync(output.fileno())
        self.retire()
        self.recover()
        self.assertFalse(temporary.exists())
        with self.factory() as session:
            self.assertEqual(session.get(PrivateUploadReservation, self.version).state, "cleaned")

    def test_recovery_refuses_symlink_without_touching_target(self):
        self.reserve()
        temporary_dir = self.store.root / "private" / str(self.resource) / str(self.version)
        temporary_dir.mkdir(parents=True)
        outside = Path(self.tmp.name) / "keep"
        outside.write_text("keep")
        (temporary_dir / ".library-symlink").symlink_to(outside)
        self.retire()
        with self.assertRaisesRegex(ValueError, "unsafe"):
            self.recover()
        self.assertEqual(outside.read_text(), "keep")
        with self.factory() as session:
            self.assertEqual(session.get(PrivateUploadReservation, self.version).state, "writing")

    def test_retirement_prevents_late_writer_and_new_reservation(self):
        self.reserve()
        self.retire()
        with self.assertRaises(RetirementOperationConflict):
            with private_upload_writer(self.factory, root=str(self.store.root), site="site",
                    owner_user_id="student@example.com", identity_epoch="a" * 64,
                    version_id=self.version, identity_resolver=lambda _owner: "a" * 64):
                self.fail("late writer reached file write")
        another = uuid4()
        another_path = self.store.relative_path_for(retention="private", resource_id=self.resource,
                                                    version_id=another, filename="private.txt")
        with self.factory.begin() as session:
            with self.assertRaises(RetirementOperationConflict):
                reserve_private_upload(session, **(self.args | {"version_id": another, "relative_path": another_path}))


if __name__ == "__main__": unittest.main()
