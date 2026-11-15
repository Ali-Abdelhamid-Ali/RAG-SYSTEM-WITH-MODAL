"""A retirement committed after candidate discovery blocks worker SQL mutation."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.access.retirement_operation import require_identity_writable, start_retirement


class JobClaimFenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, RagChatJob):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.now = datetime.now(timezone.utc).replace(tzinfo=None)

    def test_retirement_between_discovery_and_mutation_blocks_every_producer(self):
        for method, state in (("claim_next_generation", "pending"), ("claim_next_delivery", "answered"),
                              ("claim_next_failure_notice", "failed"), ("quarantine_expired_generations", "generating")):
            with self.subTest(method=method):
                owner, job_id, reference = method + "@example.com", uuid4(), "operation-" + uuid4().hex
                with self.factory.begin() as session:
                    session.add(RagChatJob(id=job_id, job_key=uuid4().hex, kind="answer", owner_user_id=owner,
                        site="site", owner_identity_epoch="a" * 64, channel_id="channel", question_message_id=str(job_id), question="question",
                        question_digest="a" * 64, state=state, available_at=self.now - timedelta(minutes=1),
                        completed_at=self.now if state == "failed" else None,
                        failure_kind="model_unavailable" if state == "failed" else None,
                        lease_expires_at=self.now - timedelta(minutes=1) if state == "generating" else None))
                called = []
                def start_between(session, *, site, owner_user_id, identity_epoch):
                    if not called:
                        called.append(True)
                        with self.factory.begin() as other:
                            start_retirement(other, reference=reference, site=site, owner_user_id=owner_user_id,
                                             identity_epoch="a" * 64)
                    return require_identity_writable(session, site=site, owner_user_id=owner_user_id, identity_epoch=identity_epoch)
                with self.factory.begin() as session:
                    repository = RagChatJobRepository(session)
                    with patch("scr.DB.crud.job_claim_fence.require_identity_writable", side_effect=start_between):
                        kwargs = {"now": self.now} if method == "quarantine_expired_generations" else {
                            "now": self.now, "lease_seconds": 60}
                        result = getattr(repository, method)(**kwargs)
                        self.assertIn(result, (None, 0))
                    self.assertTrue(called)
                with self.factory() as session:
                    row = session.get(RagChatJob, job_id)
                    self.assertEqual(row.state, state)
                    self.assertEqual(row.lease_fence, 0)

    def test_unretired_jobs_remain_claimable_and_quarantinable(self):
        for method, initial, expected in (("claim_next_generation", "pending", "processing"),
                ("claim_next_delivery", "answered", "delivering"),
                ("claim_next_failure_notice", "failed", "failed"),
                ("quarantine_expired_generations", "generating", "uncertain")):
            with self.subTest(method=method):
                job_id = uuid4()
                with self.factory.begin() as session:
                    session.add(RagChatJob(id=job_id, job_key=uuid4().hex, kind="answer",
                        owner_user_id=method + "@example.com", site="site", owner_identity_epoch="a" * 64, channel_id="channel",
                        question_message_id=str(job_id), question="question", question_digest="a" * 64,
                        state=initial, available_at=self.now - timedelta(minutes=1),
                        completed_at=self.now if initial == "failed" else None,
                        failure_kind="model_unavailable" if initial == "failed" else None,
                        lease_expires_at=self.now - timedelta(minutes=1) if initial == "generating" else None))
                with self.factory.begin() as session:
                    kwargs = {"now": self.now} if method == "quarantine_expired_generations" else {
                        "now": self.now, "lease_seconds": 60}
                    result = getattr(RagChatJobRepository(session), method)(**kwargs)
                    self.assertNotIn(result, (None, 0))
                with self.factory() as session:
                    self.assertEqual(session.get(RagChatJob, job_id).state, expected)



if __name__ == "__main__": unittest.main()
