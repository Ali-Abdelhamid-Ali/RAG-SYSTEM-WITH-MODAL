"""Retirement ledger migration preserves active subjects and operation history."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect, text


class RetirementMigrationTests(unittest.TestCase):
    def test_upgrade_and_downgrade_refuse_nonempty_history(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        @event.listens_for(engine, "connect")
        def collation(connection, _record):
            connection.create_collation("utf8mb4_unicode_ci", lambda a, b: (a > b) - (a < b))
        path = ROOT / "alembic/versions/20261115_retire_operation.py"
        spec = importlib.util.spec_from_file_location("retire_revision", path)
        revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(revision)
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                connection.execute(text("INSERT INTO rag_identity_retirement_subjects (site, owner_user_id) VALUES ('site', 'subject')"))
                with self.assertRaisesRegex(RuntimeError, "progress_loss"):
                    revision.downgrade()
        self.assertIn("rag_identity_retirement_subjects", inspect(engine).get_table_names())
        self.assertIn("rag_identity_retirement_operations", inspect(engine).get_table_names())


if __name__ == "__main__": unittest.main()
