"""Real SQLAlchemy checks for the checkpoint ownership component."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session, sessionmaker
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.stores.Orchestration.checkpoint_ownership import commit_checkpoint_scope, register_checkpoint_scope
from scr.stores.Orchestration.checkpoint_scope import memory_thread_id


class CheckpointOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        path = ROOT / "alembic/versions/20261115_checkpoint_owner.py"
        spec = importlib.util.spec_from_file_location("checkpoint_owner_revision", path)
        self.revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.revision)
        with self.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                self.revision.upgrade()

    def register(self, session, **changes):
        args = dict(owner_user_id="student@example.com", identity_epoch="a" * 64,
                    site="site", channel_id="channel")
        return register_checkpoint_scope(session, **(args | changes))

    def test_registers_and_replays_prefix_used_by_checkpointer(self):
        with Session(self.engine) as session:
            prefix = self.register(session)
            self.assertEqual(prefix, self.register(session))
            self.assertEqual(memory_thread_id(owner_user_id="student@example.com", site="site",
                                              channel_id="channel", selection_epoch=4, identity_epoch="a" * 64), prefix + "4")
            session.commit()
        with Session(self.engine) as session:
            self.assertEqual(len(session.scalars(select(CheckpointOwnership)).all()), 1)

    def test_committed_scope_is_visible_before_checkpoint_writer_runs(self):
        factory = sessionmaker(self.engine)
        prefix = commit_checkpoint_scope(factory, owner_user_id="student@example.com",
                                         identity_epoch="a" * 64, site="site", channel_id="channel")
        with factory() as independent_session:
            stored = independent_session.get(CheckpointOwnership, prefix)
            self.assertIsNotNone(stored)
            self.assertEqual(stored.identity_epoch, "a" * 64)

    def test_register_rollback_does_not_persist_scope(self):
        with Session(self.engine) as session:
            self.register(session)
            session.rollback()
        with Session(self.engine) as session:
            self.assertEqual(session.scalars(select(CheckpointOwnership)).all(), [])

    def test_distinguishes_accounts_and_refuses_invalid_epoch(self):
        with Session(self.engine) as session:
            self.register(session)
            session.commit()
            self.assertNotEqual(self.register(session), self.register(session, identity_epoch="b" * 64))
            with self.assertRaisesRegex(ValueError, "epoch"):
                self.register(session, identity_epoch="")

    def test_downgrade_refuses_destroying_ownership(self):
        with Session(self.engine) as session:
            self.register(session)
            session.commit()
        with self.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                with self.assertRaisesRegex(RuntimeError, "ownership_loss"):
                    self.revision.downgrade()
        self.assertIn("rag_checkpoint_ownership", inspect(self.engine).get_table_names())


if __name__ == "__main__":
    unittest.main()
