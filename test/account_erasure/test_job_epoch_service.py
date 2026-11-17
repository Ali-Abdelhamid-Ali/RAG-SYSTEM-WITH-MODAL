"""Service replay verifies the current account before any state mutation."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import sessionmaker
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.stores.access.retirement_operation import start_retirement
from scr.integrations.raven_job_service import (RavenJobService, RavenJobEpochReconciliation,
    RavenJobIdentityUnavailable, NativeRavenConversationStateStore)
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.integrations.frappe_rest.job_identity_epoch import AccountEpochEvidence


class _Acceptor:
    def __init__(self, factory): self.factory = factory
    def accept_native_answer(self, **kwargs):
        kwargs.pop("lock_wait_seconds", None)
        with self.factory.begin() as session:
            job = RagChatJobRepository(session).accept_native_answer_in_transaction(**kwargs)
            return SimpleNamespace(id=job.id, state=job.state)


class _State:
    def __init__(self): self.calls = 0
    def ensure_state(self, *, source, identity_epoch=None): self.calls += 1


class ServiceReplayTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        IdentityRetirementSubject.__table__.create(self.engine)
        IdentityRetirementOperation.__table__.create(self.engine)
        RetirementCompletion.__table__.create(self.engine)
        RagChatJob.__table__.create(self.engine)
        UserMemoryFact.__table__.create(self.engine)
        self.factory, self.state = sessionmaker(self.engine), _State()
        self.service = RavenJobService(session_factory=self.factory, adapter=SimpleNamespace(site="site"),
            global_queue_limit=10, owner_queue_limit=5, native_acceptor_factory=lambda: _Acceptor(self.factory),
            native_state_store_factory=lambda: self.state, job_identity_epoch_resolver=lambda _owner: AccountEpochEvidence("a" * 64, datetime(2020, 1, 1, tzinfo=timezone.utc)))
        now = datetime.now(timezone.utc)
        self.source = VerifiedRavenSource(owner_user_id="student@example.com", assigned_bot_id="bot",
            site="site", conversation_channel_id="channel", message_channel_id="channel", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=True,
            message_id="message", content="hello", message_created_at=now, role="user", source_key="key")

    def accept(self):
        return asyncio.run(self.service.accept_verified_raven_source(self.source, assistant_turn=True))

    def assert_stored(self, job_id, epoch):
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 1)
            self.assertEqual(session.get(RagChatJob, job_id).owner_identity_epoch, epoch)

    def test_matching_replay_reuses_one_job(self):
        first, second = self.accept(), self.accept()
        self.assertEqual(first.job_id, second.job_id)
        self.assert_stored(first.job_id, "a" * 64)

    def test_old_unbound_job_requires_reconciliation_without_state_write(self):
        self.service._job_identity_epoch_resolver = None
        first = self.accept()
        self.service._job_identity_epoch_resolver = lambda _owner: AccountEpochEvidence("a" * 64, datetime(2020, 1, 1, tzinfo=timezone.utc))
        calls = self.state.calls
        with self.assertRaises(RavenJobEpochReconciliation): self.accept()
        self.assertEqual(self.state.calls, calls)
        self.assert_stored(first.job_id, None)

    def test_recreated_account_cannot_replay_old_job(self):
        first = self.accept()
        self.service._job_identity_epoch_resolver = lambda _owner: AccountEpochEvidence("b" * 64, datetime(2020, 1, 1, tzinfo=timezone.utc))
        calls = self.state.calls
        with self.assertRaises(RavenJobEpochReconciliation): self.accept()
        self.assertEqual(self.state.calls, calls)
        self.assert_stored(first.job_id, "a" * 64)

    def test_first_message_older_than_account_is_refused_without_state_write(self):
        self.service._job_identity_epoch_resolver = lambda _owner: AccountEpochEvidence(
            "b" * 64, self.source.message_created_at + timedelta(microseconds=1))
        with self.assertRaises(RavenJobEpochReconciliation): self.accept()
        self.assertEqual(self.state.calls, 0)
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 0)

    def test_message_at_account_creation_boundary_is_allowed(self):
        self.service._job_identity_epoch_resolver = lambda _owner: AccountEpochEvidence(
            "a" * 64, self.source.message_created_at)
        self.assertIsNotNone(self.accept().job_id)

    def test_retirement_between_identity_lookup_and_acceptance_blocks_state_and_job(self):
        def resolve_then_retire(_owner):
            with self.factory.begin() as session:
                start_retirement(session, reference="operation-123", site="site",
                    owner_user_id="student@example.com", identity_epoch="a" * 64)
            return AccountEpochEvidence("a" * 64, datetime(2020, 1, 1, tzinfo=timezone.utc))
        self.service._job_identity_epoch_resolver = resolve_then_retire
        self.service._native_state_store_factory = None  # exercise the real guarded state store
        with self.assertRaises(RavenJobEpochReconciliation): self.accept()
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 0)
            self.assertEqual(session.scalar(select(func.count()).select_from(UserMemoryFact)), 0)

    def test_retirement_between_state_and_job_insert_blocks_job(self):
        real_state = NativeRavenConversationStateStore(self.factory)
        outer = self
        class RetiringState:
            def ensure_state(self, **kwargs):
                real_state.ensure_state(**kwargs)
                with outer.factory.begin() as session:
                    start_retirement(session, reference="operation-123", site="site",
                        owner_user_id="student@example.com", identity_epoch="a" * 64)
        self.service._native_state_store_factory = RetiringState
        with self.assertRaises(RavenJobEpochReconciliation): self.accept()
        with self.factory() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(RagChatJob)), 0)

    def test_resolver_outage_is_retryable_without_state_write(self):
        first = self.accept()
        def outage(_owner): raise RuntimeError("directory offline")
        self.service._job_identity_epoch_resolver = outage
        calls = self.state.calls
        with self.assertRaises(RavenJobIdentityUnavailable): self.accept()
        self.assertEqual(self.state.calls, calls)
        self.assert_stored(first.job_id, "a" * 64)
        self.service._job_identity_epoch_resolver = lambda _owner: AccountEpochEvidence("a" * 64, datetime(2020, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(self.accept().job_id, first.job_id)


if __name__ == "__main__": unittest.main()
