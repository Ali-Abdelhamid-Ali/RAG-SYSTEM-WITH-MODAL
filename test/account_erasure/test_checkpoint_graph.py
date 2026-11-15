"""Run the real memory graph with a local saver and durable SQLite ledger."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.access import ChatMessage, StudentAccessContext
from scr.stores.Orchestration.native_langgraph_memory import NativeLangGraphMemory
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix


class _Store(InMemoryStore):
    namespace = ("raven", "approved-facts", "site", "student@example.com")
    def __init__(self, *_args, **_kwargs):
        super().__init__()


class _Renderer:
    def render_with_metadata(self, *, access, persistent):
        return SimpleNamespace(messages=[ChatMessage(role="user", content=persistent.question)], used_fact_ids=())


class _Checkpoints:
    def __init__(self, factory, expected_prefix):
        self.factory, self.expected_prefix, self.saver = factory, expected_prefix, InMemorySaver()
        self.saw_committed_ownership = False
    @contextmanager
    def open(self):
        with self.factory() as session:
            self.saw_committed_ownership = session.get(CheckpointOwnership, self.expected_prefix) is not None
        yield self.saver
    def purge_other_epochs(self, saver, *, prefix, current_thread):
        pass


class CheckpointGraphTests(unittest.TestCase):
    def test_real_graph_writes_only_after_ownership_commit(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        CheckpointOwnership.__table__.create(engine)
        factory = sessionmaker(engine)
        prefix = memory_thread_prefix(owner_user_id="student@example.com", site="site", channel_id="channel", identity_epoch="a" * 64)
        checkpoints = _Checkpoints(factory, prefix)
        memory = NativeLangGraphMemory(session_factory=factory, checkpoints=checkpoints,
                                       renderer=_Renderer(), fact_store_factory=_Store)
        now = datetime.now(timezone.utc)
        source = VerifiedRavenSource(owner_user_id="student@example.com", assigned_bot_id="bot", site="site",
            conversation_channel_id="channel", message_channel_id="channel", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=True,
            message_id="message", content="hello", message_created_at=now, role="user", source_key="key")
        access = StudentAccessContext(user_id="student@example.com", role="student", course_offering_ids=(),
                                      identity_epoch="a" * 64)
        result = memory.assemble(access=access, site="site", channel_id="channel", selection_epoch=0,
            sources=(source,), summary=None, summary_version=0, summary_watermark=None)
        self.assertTrue(checkpoints.saw_committed_ownership)
        self.assertEqual(result.assembled.messages[-1].content, "hello")
        self.assertIsNotNone(checkpoints.saver.get_tuple({"configurable": {"thread_id": prefix + "0"}}))

    def test_recreated_account_uses_distinct_scope_from_legacy_and_previous_epoch(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        CheckpointOwnership.__table__.create(engine)
        factory = sessionmaker(engine)
        base = dict(owner_user_id="student@example.com", site="site", channel_id="channel")
        prefixes = [memory_thread_prefix(**base, identity_epoch=epoch) for epoch in (None, "a" * 64, "b" * 64)]
        self.assertEqual(len(set(prefixes)), 3)
        checkpoints = _Checkpoints(factory, prefixes[0])
        memory = NativeLangGraphMemory(session_factory=factory, checkpoints=checkpoints,
                                       renderer=_Renderer(), fact_store_factory=_Store)
        now = datetime.now(timezone.utc)
        for epoch, prefix, message in zip((None, "a" * 64, "b" * 64), prefixes, ("legacy", "old", "new")):
            checkpoints.expected_prefix = prefix
            source = VerifiedRavenSource(owner_user_id=base["owner_user_id"], assigned_bot_id="bot", site="site",
                conversation_channel_id="channel", message_channel_id="channel", source_title=None,
                channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=True,
                message_id=message, content=message, message_created_at=now, role="user", source_key=message)
            access = StudentAccessContext(user_id=base["owner_user_id"], role="student", course_offering_ids=(),
                                          identity_epoch=epoch)
            result = memory.assemble(access=access, site="site", channel_id="channel", selection_epoch=0,
                sources=(source,), summary=None, summary_version=0, summary_watermark=None)
            self.assertEqual(result.prior_messages, ())
            self.assertEqual(result.assembled.messages[-1].content, message)
        for prefix in prefixes:
            self.assertIsNotNone(checkpoints.saver.get_tuple({"configurable": {"thread_id": prefix + "0"}}))
        with factory() as session:
            self.assertIsNone(session.get(CheckpointOwnership, prefixes[0]))
            self.assertEqual(session.get(CheckpointOwnership, prefixes[1]).identity_epoch, "a" * 64)
            self.assertEqual(session.get(CheckpointOwnership, prefixes[2]).identity_epoch, "b" * 64)


if __name__ == "__main__":
    unittest.main()
