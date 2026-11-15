"""A killed upload process leaves a durable reservation and recoverable tempfile."""
import os
from pathlib import Path
import subprocess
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
from scr.DB.models.rag_library import RagLibraryVersion
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.library.private_upload_reservation import reserve_private_upload, recover_private_upload
from scr.stores.library.storage import LibraryOriginalStore

_CHILD = r'''
import os, sys
from pathlib import Path
from uuid import UUID
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.stores.library.private_upload_reservation import private_upload_writer
from scr.stores.library.storage import LibraryOriginalStore
engine = create_engine("sqlite:///" + sys.argv[1])
@event.listens_for(engine, "connect")
def collation(connection, _record):
    connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
store = LibraryOriginalStore(Path(sys.argv[2]))
resource, version = UUID(sys.argv[3]), UUID(sys.argv[4])
with private_upload_writer(sessionmaker(engine), root=str(store.root), site="site",
        owner_user_id="student@example.com", identity_epoch="a" * 64, version_id=version, identity_resolver=lambda _owner: "a" * 64):
    os.replace = lambda *_args: os._exit(73)
    store.write_private_original(resource_id=resource, version_id=version, filename="file.txt", content=b"private")
'''


class UploadProcessCrashTests(unittest.TestCase):
    def test_process_exit_after_fsync_before_rename_is_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "db.sqlite")
            engine = create_engine("sqlite:///" + db)
            self.addCleanup(engine.dispose)
            @event.listens_for(engine, "connect")
            def collation(connection, _record):
                connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
            for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, PrivateUploadReservation, RagLibraryVersion):
                model.__table__.create(engine)
            factory, store = sessionmaker(engine), LibraryOriginalStore(Path(tmp) / "originals")
            store.root.mkdir()
            resource, version = uuid4(), uuid4()
            path = store.relative_path_for(retention="private", resource_id=resource, version_id=version, filename="file.txt")
            with factory.begin() as session:
                reserve_private_upload(session, site="site", owner_user_id="student@example.com", identity_epoch="a" * 64,
                                       resource_id=resource, version_id=version, relative_path=path)
            env = dict(os.environ, PYTHONPATH=str(ROOT))
            child = subprocess.run([sys.executable, "-c", _CHILD, db, str(store.root), str(resource), str(version)],
                                   env=env, check=False, timeout=10)
            self.assertEqual(child.returncode, 73)
            directory = store.root / "private" / str(resource) / str(version)
            self.assertEqual(len(list(directory.glob(".library-*"))), 1)
            with factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site",
                                 owner_user_id="student@example.com", identity_epoch="a" * 64)
            recover_private_upload(factory, original_store=store, root=str(store.root),
                                   reference="operation-123", version_id=version)
            self.assertEqual(list(directory.iterdir()), [])
            with factory() as session:
                self.assertEqual(session.get(PrivateUploadReservation, version).state, "cleaned")


if __name__ == "__main__": unittest.main()
