"""Exercise native acceptance and its detached claim with the real repository."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sys
import unittest
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker
from scr.DB.crud.jobs import JobConflict, RagChatJobRepository
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.stores.access.retirement_operation import start_retirement, RetirementOperationConflict
from scr.integrations.job_epoch_snapshot import stored_job_epoch
from scr.stores.access import StudentAccessContext
from scr.stores.Orchestration.checkpoint_ownership import commit_checkpoint_scope
from scr.DB.models.checkpoint_ownership import CheckpointOwnership


class NativeJobEpochTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        IdentityRetirementSubject.__table__.create(self.engine)
        IdentityRetirementOperation.__table__.create(self.engine)
        RetirementCompletion.__table__.create(self.engine)
        RagChatJob.__table__.create(self.engine)
        CheckpointOwnership.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.job_id = uuid4()

    def accept(self, session, epoch, *, message="message"):
        return RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=StudentAccessContext(user_id="student@example.com", role="student",
                course_offering_ids=(), identity_epoch=epoch),
            job_id=self.job_id, site="site", channel_id="channel", question_message_id=message,
            question="hello", question_digest=sha256(b"hello").hexdigest(),
            raven_reply_message_id=None, global_queue_limit=10, owner_queue_limit=5, assistant_turn=True)

    def test_accepted_epoch_flows_to_claim_and_checkpoint_ledger(self):
        with self.factory.begin() as session:
            job = self.accept(session, "a" * 64)
            job.lease_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=1)
            session.flush()
            claimed = RagChatJobRepository._claimed(job)
        self.assertEqual(claimed.owner_identity_epoch, "a" * 64)
        prefix = commit_checkpoint_scope(self.factory, owner_user_id=claimed.owner_user_id,
            identity_epoch=claimed.owner_identity_epoch, site=claimed.site, channel_id=claimed.channel_id)
        with self.factory() as session:
            self.assertEqual(session.get(CheckpointOwnership, prefix).identity_epoch, "a" * 64)

    def test_replay_preserves_epoch_and_rejects_changed_source(self):
        with self.factory.begin() as session:
            self.accept(session, "a" * 64)
        found, saved_epoch = stored_job_epoch(self.factory, self.job_id)
        self.assertTrue(found)
        with self.factory.begin() as session:
            self.assertEqual(self.accept(session, saved_epoch).owner_identity_epoch, "a" * 64)
            with self.assertRaises(JobConflict):
                self.accept(session, saved_epoch, message="other-message")
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 1)
        with self.factory.begin() as session:
            with self.assertRaises(JobConflict):
                self.accept(session, "b" * 64)

    def test_retirement_started_after_identity_read_blocks_job_transaction(self):
        with self.factory.begin() as session:
            start_retirement(session, reference="operation-123", site="site",
                owner_user_id="student@example.com", identity_epoch="a" * 64)
        with self.factory.begin() as session:
            with self.assertRaises(RetirementOperationConflict):
                self.accept(session, "a" * 64)
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 0)

    def test_old_job_replay_keeps_null_epoch(self):
        with self.factory.begin() as session:
            self.accept(session, None)
        self.assertEqual(stored_job_epoch(self.factory, self.job_id), (True, None))
        with self.factory.begin() as session:
            self.assertIsNone(self.accept(session, None).owner_identity_epoch)


if __name__ == "__main__":
    unittest.main()
