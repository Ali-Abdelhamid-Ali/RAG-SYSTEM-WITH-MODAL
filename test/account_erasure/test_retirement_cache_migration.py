"""Cache receipt migration retains durable revocation evidence."""
import importlib.util
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


class CacheMigrationTests(unittest.TestCase):
    def test_upgrade_and_refuse_evidence_loss(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        path = ROOT / 'alembic/versions/20261115_cache_drain.py'
        spec = importlib.util.spec_from_file_location('cache_revision', path)
        revision = importlib.util.module_from_spec(spec); spec.loader.exec_module(revision)
        self.assertEqual(revision.down_revision, '20261115_checkpoint_receipt')
        with engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                revision.upgrade()
                connection.execute(text("INSERT INTO rag_retirement_cache_drains (reference, revoked_at) VALUES ('operation-123', CURRENT_TIMESTAMP)"))
                with self.assertRaisesRegex(RuntimeError, 'evidence_loss'): revision.downgrade()
        self.assertIn('rag_retirement_cache_drains', inspect(engine).get_table_names())


if __name__ == '__main__': unittest.main()
