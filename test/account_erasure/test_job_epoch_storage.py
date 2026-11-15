"""Persistence and migration checks for the nullable accepted-account epoch."""
import importlib.util
from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session
from scr.DB.models.rag_chat_job import RagChatJob


class JobEpochStorageTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def sqlite_collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))

    def test_orm_keeps_epoch_and_preserves_old_null_rows(self):
        RagChatJob.__table__.create(self.engine)
        ids = [uuid4(), uuid4()]
        with Session(self.engine) as session:
            for index, job_id in enumerate(ids):
                session.add(RagChatJob(id=job_id, job_key=str(job_id), kind="answer",
                    owner_user_id="student@example.com", site="site", channel_id="channel",
                    question_message_id=str(job_id), owner_identity_epoch=None if index == 0 else "a" * 64))
            session.commit()
        with Session(self.engine) as session:
            self.assertIsNone(session.get(RagChatJob, ids[0]).owner_identity_epoch)
            self.assertEqual(session.get(RagChatJob, ids[1]).owner_identity_epoch, "a" * 64)

    def test_migration_adds_nullable_column_and_refuses_data_loss(self):
        path = ROOT / "alembic/versions/20261115_job_owner_epoch.py"
        spec = importlib.util.spec_from_file_location("job_epoch_revision", path)
        revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(revision)
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE rag_chat_jobs (id INTEGER PRIMARY KEY)"))
            connection.execute(text("INSERT INTO rag_chat_jobs (id) VALUES (1)"))
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                self.assertIsNone(connection.execute(text("SELECT owner_identity_epoch FROM rag_chat_jobs")).scalar_one())
                connection.execute(text("UPDATE rag_chat_jobs SET owner_identity_epoch = :epoch"), {"epoch": "a" * 64})
                with self.assertRaisesRegex(RuntimeError, "identity_loss"):
                    revision.downgrade()
        self.assertIn("owner_identity_epoch", {c["name"] for c in inspect(self.engine).get_columns("rag_chat_jobs")})


if __name__ == "__main__":
    unittest.main()
