"""Execute the SQL-pass receipt migration on disposable SQLite only."""
import importlib.util
from pathlib import Path
import unittest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parents[2]


class SQLReceiptMigrationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        path = ROOT / 'alembic/versions/20261115_sql_receipt.py'
        spec = importlib.util.spec_from_file_location('sql_receipt_revision_test', path)
        self.revision = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.revision)

    def test_nonempty_receipt_cannot_be_dropped_by_downgrade(self):
        self.assertEqual(self.revision.down_revision, '20261115_cache_drain')
        with self.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                self.revision.upgrade()
                connection.execute(text('INSERT INTO rag_retirement_sql_receipts '
                    '(reference, counts_json) VALUES (:reference, :counts)'),
                    {'reference': 'operation-123', 'counts': '{"jobs":1}'})
                with self.assertRaisesRegex(RuntimeError, 'progress_loss'):
                    self.revision.downgrade()
                self.assertEqual(connection.execute(text(
                    'SELECT counts_json FROM rag_retirement_sql_receipts')).scalar_one(), '{"jobs":1}')

    def test_empty_receipt_migration_can_be_reversed(self):
        with self.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                self.revision.upgrade()
                self.revision.downgrade()
        self.assertNotIn('rag_retirement_sql_receipts', inspect(self.engine).get_table_names())


if __name__ == '__main__': unittest.main()
