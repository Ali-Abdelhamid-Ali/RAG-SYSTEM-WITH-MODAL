"""Recovery waits for a writer even after the SQL subject lock is lost."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryVersion
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.library.private_upload_reservation import reserve_private_upload, recover_private_upload
from scr.stores.library.semantic_scope_lock import semantic_version_lock
from scr.stores.library.storage import LibraryOriginalStore


class PrivateUploadRaceTests(unittest.TestCase):
    def test_recovery_waits_for_writer_that_lost_database_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine("sqlite:///" + str(Path(tmp) / "db.sqlite"))
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, "connect")
            def collation(connection, _record):
                connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation, RagLibraryVersion):
                model.__table__.create(engine)
            factory = sessionmaker(engine)
            store = LibraryOriginalStore(Path(tmp) / "originals")
            store.root.mkdir()
            resource, version = uuid4(), uuid4()
            path = store.relative_path_for(retention="private", resource_id=resource, version_id=version, filename="file.txt")
            with factory.begin() as session:
                reserve_private_upload(session, site="site", owner_user_id="student@example.com", identity_epoch="a" * 64,
                                       resource_id=resource, version_id=version, relative_path=path)
            done, errors = threading.Event(), []
            def recover():
                try:
                    recover_private_upload(factory, original_store=store, root=str(store.root),
                                           reference="operation-123", version_id=version)
                except Exception as error: errors.append(error)
                finally: done.set()
            with semantic_version_lock(str(store.root), version):
                # This models a writer still holding flock after its DB connection died.
                with factory.begin() as session:
                    start_retirement(session, reference="operation-123", site="site",
                                     owner_user_id="student@example.com", identity_epoch="a" * 64)
                thread = threading.Thread(target=recover)
                thread.start()
                self.assertFalse(done.wait(0.1))
                store.write_private_original(resource_id=resource, version_id=version,
                                             filename="file.txt", content=b"late private bytes")
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse((store.root / path).exists())
            with factory() as session:
                self.assertEqual(session.get(PrivateUploadReservation, version).state, "cleaned")


if __name__ == "__main__": unittest.main()
