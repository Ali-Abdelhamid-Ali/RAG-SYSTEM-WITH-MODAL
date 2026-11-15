"""Sweep authorized checkpoint scopes, including orphan writes/blobs."""
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.DB.crud.memory import ChatMemoryRepository
from scr.stores.access import StudentAccessContext
from uuid import uuid4
from datetime import datetime, timezone
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.stores.access.retirement_operation import RetirementOperationConflict, start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix


class _Cursor:
    def __init__(self, saver): self.saver, self.result = saver, []
    def __enter__(self): return self
    def __exit__(self, *_args): pass
    def execute(self, sql, params):
        table = sql.split("FROM ")[1].split()[0]
        prefix = params[0][:-1]
        self.result = [(item,) for item in self.saver.tables[table] if item.startswith(prefix)]
    def fetchall(self): return self.result


class _Saver:
    def __init__(self):
        self.tables = {"checkpoints": set(), "checkpoint_blobs": set(), "checkpoint_writes": set()}
        self.conn, self.fail_once = self, False
    def cursor(self): return _Cursor(self)
    def delete_thread(self, thread):
        if self.fail_once:
            self.fail_once = False
            raise OSError("simulated checkpoint outage")
        for rows in self.tables.values(): rows.discard(thread)


class _Store:
    def __init__(self): self.saver = _Saver()
    def schema_presence(self): return frozenset(self.saver.tables)
    @contextmanager
    def open(self): yield self.saver


class CheckpointSweepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "db.sqlite"))
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, CheckpointOwnership, RetirementCheckpointReceipt, UserMemoryFact, RetirementCacheDrain):
            model.__table__.create(self.engine)
        self.factory, self.store = sessionmaker(self.engine), _Store()
        owner, epoch = "student@example.com", "a" * 64
        self.prefix = memory_thread_prefix(owner_user_id=owner, site="site", channel_id="channel", identity_epoch=epoch)
        self.legacy = memory_thread_prefix(owner_user_id=owner, site="site", channel_id="channel")
        other = memory_thread_prefix(owner_user_id="other@example.com", site="site", channel_id="channel", identity_epoch=epoch)
        with self.factory.begin() as session:
            operation = start_retirement(session, reference="operation-123", site="site", owner_user_id=owner, identity_epoch=epoch)
            operation.state = "semantic_swept"
            session.add(CheckpointOwnership(prefix=self.prefix, owner_user_id=owner, identity_epoch=epoch,
                                            site="site", channel_id="channel"))
        self.store.saver.tables["checkpoints"].update({self.prefix + "0", self.legacy + "0", other + "0"})
        self.store.saver.tables["checkpoint_blobs"].add(self.prefix + "1")
        self.store.saver.tables["checkpoint_writes"].add(self.prefix + "2")
        self.barrier = RetirementWorkerBarrier(self.tmp.name, self.factory)
        self.token = self.barrier.acquire_retirement(reference="operation-123")
        self.addCleanup(self.token.close)

    def sweep(self):
        return sweep_retirement_checkpoints(self.factory, reference="operation-123",
                                             checkpoint_store=self.store, barrier_token=self.token, conversation_data=create_erasure_ports().conversation_sql)

    def test_retry_removes_all_owned_rows_and_preserves_legacy_and_other(self):
        self.store.saver.fail_once = True
        with self.assertRaises(OSError): self.sweep()
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementCheckpointReceipt, ("operation-123", self.prefix)))
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.sweep(), 1)
        self.assertIn(self.legacy + "0", self.store.saver.tables["checkpoints"])
        self.assertFalse(any(item.startswith(self.prefix) for rows in self.store.saver.tables.values() for item in rows))
        self.assertEqual(len(self.store.saver.tables["checkpoints"]), 2)
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetirementCheckpointReceipt, ("operation-123", self.prefix)))
            self.assertEqual(session.get(IdentityRetirementOperation, "operation-123").state, "known_checkpoints_swept")

    def test_invalid_thread_or_missing_exclusive_barrier_is_refused(self):
        self.store.saver.tables["checkpoints"].add(self.prefix + "invalid")
        with self.assertRaises(RetirementOperationConflict): self.sweep()

    def test_legacy_scope_is_swept_and_other_scopes_preserved(self):
        with self.factory.begin() as session:
            ChatMemoryRepository(session).ensure_native_conversation_state(
                access=StudentAccessContext(user_id='student@example.com', role='student', course_offering_ids=()),
                state_id=uuid4(), site='site', channel_id='channel', enable_default_title=False)
            session.add(RetirementCacheDrain(reference='operation-123', revoked_at=datetime.now(timezone.utc)))
        self.store.saver.tables['checkpoint_writes'].add(self.legacy + '1')
        self.assertEqual(self.sweep(), 2)
        self.assertFalse(any(item.startswith(self.legacy) for rows in self.store.saver.tables.values() for item in rows))
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetirementCheckpointReceipt, ('operation-123', self.legacy)))

    def test_legacy_requires_committed_revocation_before_any_external_delete(self):
        with self.factory.begin() as session:
            ChatMemoryRepository(session).ensure_native_conversation_state(
                access=StudentAccessContext(user_id='student@example.com', role='student', course_offering_ids=()),
                state_id=uuid4(), site='site', channel_id='channel', enable_default_title=False)
        before = {name: set(rows) for name, rows in self.store.saver.tables.items()}
        with self.assertRaisesRegex(RetirementOperationConflict, 'revocation receipt'):
            self.sweep()
        self.assertEqual(self.store.saver.tables, before)
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementCheckpointReceipt, ('operation-123', self.legacy)))

    def test_absent_schema_records_absence_partial_schema_refuses(self):
        self.store.schema_presence = lambda: frozenset({'checkpoints'})
        with self.assertRaisesRegex(RetirementOperationConflict, 'schema'):
            self.sweep()
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementCheckpointReceipt, ('operation-123', self.prefix)))
        self.store.schema_presence = lambda: frozenset()
        self.assertEqual(self.sweep(), 1)
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetirementCheckpointReceipt, ('operation-123', self.prefix)))
        self.token.close()
        with self.assertRaises(RetirementOperationConflict): self.sweep()


if __name__ == "__main__": unittest.main()
