"""Sweep only authorized v2 checkpoint scopes, including orphan writes/blobs."""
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
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints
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
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, CheckpointOwnership, RetirementCheckpointReceipt):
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
                                             checkpoint_store=self.store, barrier_token=self.token)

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
        self.token.close()
        with self.assertRaises(RetirementOperationConflict): self.sweep()


if __name__ == "__main__": unittest.main()
