"""Characterize captured production purge SQL; not a MariaDB/runtime acceptance test."""
import ast
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'scr/DB/alembic_ownership.py'


def captured_purge():
    tree = ast.parse(SOURCE.read_text())
    names = {'PURGE_ROW', 'CLEAR_REFERENCE', 'RETAIN_ROW', 'IDENTITY_COLUMNS',
             'BROWSER_AUTH_IDENTITY_COLUMNS', 'MOBILE_ASSISTANT_IDENTITY_COLUMNS',
             '_RETIREMENT_IDENTITY_COLUMNS',
             'ACTIVE_IDENTITY_COLUMNS'}
    nodes = []
    for node in tree.body:
        target = node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(node, ast.Assign):
            target = node.targets[0]
        if isinstance(target, ast.Name) and target.id in names:
            nodes.append(node)
        if isinstance(node, ast.FunctionDef) and node.name == 'purge_retired_identity':
            nodes.append(node)
    namespace = {'text': lambda statement: statement}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), namespace)
    namespace['ACTIVE_OWNED_TABLES'] = {row[0] for row in namespace['ACTIVE_IDENTITY_COLUMNS']}
    return namespace


class Result:
    def __init__(self, cursor):
        self.cursor, self.rowcount = cursor, cursor.rowcount

    def scalar_one(self):
        return self.cursor.fetchone()[0]


class Connection:
    def __init__(self, database):
        self.database = database

    def execute(self, statement, parameters):
        return Result(self.database.execute(statement, parameters))


class RetirementCleanupOrder(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='makkah-erasure-characterization-')
        self.addCleanup(self.directory.cleanup)
        self.database = sqlite3.connect(':memory:')
        self.addCleanup(self.database.close)
        self.database.execute('PRAGMA foreign_keys=ON')
        self.namespace = captured_purge()
        columns = {}
        for table, column, _rule in self.namespace['ACTIVE_IDENTITY_COLUMNS']:
            columns.setdefault(table, set()).add(column)
        for table, fields in columns.items():
            definitions = ['id TEXT PRIMARY KEY'] + [f'{column} TEXT' for column in sorted(fields)]
            if table == 'rag_library_versions':
                definitions += ['resource_id TEXT REFERENCES rag_library_resources(id) ON DELETE CASCADE']
            self.database.execute(f'CREATE TABLE {table} ({", ".join(definitions)})')
        self.database.execute('CREATE TABLE rag_library_jobs '
                              '(id TEXT PRIMARY KEY, resource_id TEXT REFERENCES '
                              'rag_library_resources(id) ON DELETE CASCADE)')
        self.database.execute('CREATE TABLE academic_results (student TEXT, grade TEXT)')
        self.database.execute("INSERT INTO academic_results VALUES ('retiring-user', 'retained')")

    def seed_resource(self, identifier, owner, creator):
        path = Path(self.directory.name) / f'{identifier}.pdf'
        path.write_bytes(b'%PDF-1.4 synthetic local test only')
        self.database.execute('INSERT INTO rag_library_resources '
                              '(id,owner_user_id,created_by_user_id) VALUES (?,?,?)',
                              (identifier, owner, creator))
        self.database.execute('INSERT INTO rag_library_versions '
                              '(id,resource_id,created_by_user_id) VALUES (?,?,?)',
                              (identifier + '-version', identifier, creator))
        self.database.execute('INSERT INTO rag_library_jobs VALUES (?,?)',
                              (identifier + '-cleanup', identifier))
        return path

    def purge(self):
        return self.namespace['purge_retired_identity'](Connection(self.database), 'retiring-user')

    def count(self, table):
        return self.database.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_existing_purge_loses_cleanup_rows_but_leaves_original_bytes(self):
        path = self.seed_resource('private', 'retiring-user', 'retiring-user')
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        report = self.purge()
        self.assertEqual(report['rag_library_resources.owner_user_id'], 1)
        self.assertEqual(self.count('rag_library_resources'), 0)
        self.assertEqual(self.count('rag_library_versions'), 0)
        self.assertEqual(self.count('rag_library_jobs'), 0)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_another_owners_resource_and_cleanup_survive(self):
        path = self.seed_resource('other', 'another-user', 'another-user')
        self.purge()
        for table in ('rag_library_resources', 'rag_library_versions', 'rag_library_jobs'):
            self.assertEqual(self.count(table), 1)
        self.assertTrue(path.exists())

    def test_shared_provenance_and_academic_rows_survive(self):
        path = self.seed_resource('shared', None, 'retiring-user')
        report = self.purge()
        self.assertEqual(report['retained.rag_library_resources.created_by_user_id'], 1)
        self.assertEqual(report['retained.rag_library_versions.created_by_user_id'], 1)
        self.assertEqual(self.count('academic_results'), 1)
        self.assertEqual(self.count('rag_library_jobs'), 1)
        self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
