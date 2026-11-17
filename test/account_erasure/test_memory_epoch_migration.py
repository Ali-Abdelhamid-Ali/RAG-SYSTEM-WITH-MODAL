"""Memory epoch migration preserves NULL legacy rows and guards rollback."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text


class MemoryEpochMigrationTests(unittest.TestCase):
    def test_legacy_null_and_nonempty_downgrade_refusal(self):
        engine = create_engine('sqlite://'); self.addCleanup(engine.dispose)
        path = ROOT / 'alembic/versions/20261115_memory_epoch.py'
        spec = importlib.util.spec_from_file_location('memory_epoch_revision', path)
        revision = importlib.util.module_from_spec(spec); spec.loader.exec_module(revision)
        self.assertEqual(revision.down_revision, '20261115_sql_receipt')
        with engine.begin() as conn:
            conn.execute(text('CREATE TABLE user_memory_facts (id INTEGER PRIMARY KEY)'))
            conn.execute(text('INSERT INTO user_memory_facts (id) VALUES (1)'))
            with Operations.context(MigrationContext.configure(conn)):
                revision.upgrade()
                self.assertIsNone(conn.execute(text('SELECT owner_identity_epoch FROM user_memory_facts')).scalar())
                conn.execute(text("UPDATE user_memory_facts SET owner_identity_epoch = 'bound'"))
                with self.assertRaisesRegex(RuntimeError, 'evidence_loss'): revision.downgrade()


if __name__ == '__main__': unittest.main()
