"""Real dispatcher entry methods respect the shared/exclusive worker barrier."""
import asyncio
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.integrations.raven_job_service import RavenJobDispatcher
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier


class RetirementWorkerBarrierTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()))
        with self.engine.begin() as connection:
            connection.execute(text("CREATE TABLE rag_identity_retirement_subjects (site VARCHAR(255) COLLATE NOCASE NOT NULL, "
                "owner_user_id VARCHAR(140) COLLATE NOCASE NOT NULL, active_reference VARCHAR(64), "
                "PRIMARY KEY (site, owner_user_id))"))
        IdentityRetirementOperation.__table__.create(self.engine)
        RetirementCompletion.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine)
        self.barrier = RetirementWorkerBarrier(self.tmp.name, self.factory)
        self.job = SimpleNamespace(id=uuid4(), site="site", owner_user_id="student@example.com",
            owner_identity_epoch="a" * 64, kind="summary", chat_id=None, lease_fence=1, rag_library_selection_json=None)
        self.dispatcher = object.__new__(RavenJobDispatcher)
        self.dispatcher._retirement_worker_barrier = self.barrier
        self.dispatcher._job_execution_span = lambda *_args: nullcontext()
        self.dispatcher._repo_call = AsyncMock(return_value=False)
        self.dispatcher._defer_for_cold_model = AsyncMock(return_value=False)
        self.dispatcher._enter_owner = AsyncMock(return_value=True)
        self.dispatcher._leave_owner = AsyncMock()
        self.dispatcher._settings = SimpleNamespace(max_pre_dispatch_elapsed_seconds=30, polling_seconds=1,
            delivery_retry_delay_seconds=1, failure_notice_retry_delay_seconds=1)

    async def test_active_generation_blocks_drain_then_late_worker_is_rejected(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def provider(_job):
            calls.append("provider")
            entered.set()
            await release.wait()
        self.dispatcher._native_generation_handler = provider
        task = asyncio.create_task(self.dispatcher._run_claimed_generation(self.job))
        await asyncio.wait_for(entered.wait(), timeout=3)
        with self.factory.begin() as session:
            start_retirement(session, reference="operation-123", site="site",
                owner_user_id=self.job.owner_user_id, identity_epoch="a" * 64)
        self.assertIsNone(self.barrier.acquire_retirement(reference="operation-123"))
        release.set()
        await asyncio.wait_for(task, timeout=3)
        token = self.barrier.acquire_retirement(reference="operation-123")
        self.assertIsNotNone(token)
        token.close()
        await self.dispatcher._run_claimed_generation(self.job)
        self.assertEqual(calls, ["provider"])

    async def test_actual_delivery_and_notice_hold_barrier_during_callback(self):
        for method in ("_run_claimed_delivery", "_run_claimed_failure_notice"):
            with self.subTest(method=method):
                # Separate user for each subtest keeps the first retirement fence independent.
                owner = "delivery-" + method + "@example.com"
                job = SimpleNamespace(id=uuid4(), site="site", owner_user_id=owner, owner_identity_epoch="a" * 64, kind="answer", chat_id=None,
                    lease_fence=1, question="question", question_digest="a" * 64, channel_id="channel",
                    question_message_id="message", source_revision=0, failure_kind="provider_unavailable")
                entered, release = asyncio.Event(), asyncio.Event()
                class Delivery:
                    async def deliver(self, _payload):
                        entered.set()
                        await release.wait()
                        return SimpleNamespace(raven_reply_message_id=None)
                self.dispatcher._delivery = Delivery()
                self.dispatcher._load_answer_for_delivery = AsyncMock(return_value="answer")
                self.dispatcher._native_worker_call = AsyncMock(return_value=())
                task = asyncio.create_task(getattr(self.dispatcher, method)(job))
                await asyncio.wait_for(entered.wait(), timeout=3)
                reference = "operation-" + str(uuid4())
                with self.factory.begin() as session:
                    start_retirement(session, reference=reference, site="site", owner_user_id=owner,
                                     identity_epoch="a" * 64)
                self.assertIsNone(self.barrier.acquire_retirement(reference=reference))
                release.set()
                await asyncio.wait_for(task, timeout=3)
                token = self.barrier.acquire_retirement(reference=reference)
                self.assertIsNotNone(token)
                token.close()

    async def test_database_equivalent_owner_spellings_share_the_same_barrier(self):
        worker = self.barrier.acquire_worker(site="SITE", owner_user_id="Student@example.com", identity_epoch="a" * 64)
        self.assertIsNotNone(worker)
        try:
            with self.factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site",
                    owner_user_id="student@example.com", identity_epoch="a" * 64)
            self.assertIsNone(self.barrier.acquire_retirement(reference="operation-123"))
        finally:
            worker.close()
        retired = self.barrier.acquire_retirement(reference="operation-123")
        self.assertIsNotNone(retired)
        retired.close()

    async def test_delivery_and_failure_notice_cannot_enter_after_retirement(self):
        with self.factory.begin() as session:
            start_retirement(session, reference="operation-123", site="site",
                owner_user_id=self.job.owner_user_id, identity_epoch="a" * 64)
        self.dispatcher._run_claimed_delivery_unfenced = AsyncMock()
        self.dispatcher._run_claimed_failure_notice_unfenced = AsyncMock()
        await self.dispatcher._run_claimed_delivery(self.job)
        await self.dispatcher._run_claimed_failure_notice(self.job)
        self.dispatcher._run_claimed_delivery_unfenced.assert_not_awaited()
        self.dispatcher._run_claimed_failure_notice_unfenced.assert_not_awaited()


if __name__ == "__main__": unittest.main()
