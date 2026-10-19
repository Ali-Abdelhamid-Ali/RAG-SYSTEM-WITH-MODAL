"""Synthetic Press facade only; no Frappe import or database."""
from datetime import datetime
import io
from contextlib import redirect_stdout
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import reader


def row(doctype, **values):
    return {key: values.get(key) for key in reader.FIELDS[doctype]}


class Fake:
    def __init__(self):
        self.calls = []
        self.cleanup = []
        self.db = SimpleNamespace(get_value=self.exact, rollback=lambda: self.cleanup.append('rollback'))
        self.utils = SimpleNamespace(now_datetime=lambda: datetime(2026, 10, 17, 12))

    def init(self, **kwargs):
        self.calls.append(('init', kwargs))

    def connect(self):
        self.calls.append(('connect',))

    def set_user(self, user):
        self.calls.append(('user', user))

    def destroy(self):
        self.cleanup.append('destroy')

    def exact(self, doctype, name, fields, as_dict):
        assert fields == list(reader.FIELDS[doctype]) and as_dict
        self.calls.append(('exact', doctype, name))
        if doctype == 'Bench':
            return row(doctype, name=name, group=reader.GROUP, candidate='candidate-current', build='build-current')
        if doctype == 'Deploy Candidate':
            return row(doctype, name=name, group=reader.GROUP, intel_build='build-current')
        return row(doctype, name=name)

    def get_all(self, doctype, **kwargs):
        assert kwargs['fields'] == list(reader.FIELDS[doctype])
        assert 0 < kwargs['limit_page_length'] <= 17
        self.calls.append(('list', doctype, kwargs))
        if doctype == 'Bench App':
            return [row(doctype, idx=i + 1, app=f'app{i}') for i in range(15)]
        if doctype == 'App Source':
            return [row(doctype, name='source-now', app='raven_chat_bridge', branch='unknown-current')]
        return []


class ReaderTests(unittest.TestCase):
    def test_default_never_imports_frappe(self):
        with patch.object(reader.importlib, 'import_module', side_effect=AssertionError), redirect_stdout(io.StringIO()):
            self.assertEqual(reader.main([]), 0)

    def test_success_has_strict_fields_caps_and_cleanup(self):
        fake = Fake()
        result = reader.run_read(fake)
        self.assertEqual(result['status'], 'READ_ONLY_COMPLETE_NOT_DEPLOY_APPROVAL')
        self.assertEqual(fake.cleanup, ['rollback', 'destroy'])
        queries = [call for call in fake.calls if call[0] == 'list']
        releases = next(call for call in queries if call[1] == 'App Release')
        self.assertEqual(releases[2]['filters'], {'source': 'source-now', 'app': 'raven_chat_bridge'})
        active = next(call for call in queries if call[1] == 'Deploy Candidate Build')
        self.assertEqual(active[2]['filters']['modified'], ['>', datetime(2026, 10, 17, 8)])

    def test_full_page_fails_without_followup(self):
        fake = Fake()
        fake.get_all = lambda *args, **kwargs: [row('App Source')] * 5
        with self.assertRaises(reader.Refused):
            reader.bounded(fake, 'App Source', {'app': 'raven_chat_bridge'}, 4)

    def test_extra_field_refused(self):
        with self.assertRaises(reader.Refused):
            reader.normalize('App Release', dict(row('App Release'), password='never-output'))

    def test_sixteen_apps_are_allowed_with_fixed_sentinel_query(self):
        fake = Fake()
        seen = []
        def all_rows(doctype, **kwargs):
            seen.append(kwargs['limit_page_length'])
            return [row(doctype, idx=i + 1) for i in range(16)]
        fake.get_all = all_rows
        self.assertEqual(len(reader.children(fake, 'Release Group App', reader.GROUP, 'Release Group')), 16)
        self.assertEqual(seen, [17])

    def test_latest_five_releases_are_not_an_overflow(self):
        fake = Fake()
        def latest(doctype, **kwargs):
            self.assertEqual(kwargs['limit_page_length'], 5)
            self.assertEqual(kwargs['order_by'], 'creation desc')
            return [row(doctype, name=f'release-{i}') for i in range(5)]
        fake.get_all = latest
        self.assertEqual(len(reader.bounded(fake, 'App Release', {'source': 'source'}, 5, 'creation desc', recent_only=True)), 5)

    def test_unknown_field_framework_error_is_sanitized_and_closed(self):
        fake = Fake()
        fake.exact = lambda *args, **kwargs: None
        fake.db.get_value = lambda *args, **kwargs: (_ for _ in ()).throw(ValueError('secret SQL or credential'))
        result = reader.run_read(fake)
        self.assertEqual(result['errorclass'], 'ValueError')
        self.assertNotIn('secret', str(result))
        self.assertEqual(fake.cleanup, ['rollback', 'destroy'])

    def test_partial_connect_failure_rolls_back_and_closes(self):
        fake = Fake()
        fake.connect = lambda: (_ for _ in ()).throw(ConnectionError('private'))
        self.assertEqual(reader.run_read(fake)['status'], 'STOP')
        self.assertEqual(fake.cleanup, ['rollback', 'destroy'])

    def test_cleanup_failure_is_stop(self):
        fake = Fake()
        fake.db.rollback = lambda: (_ for _ in ()).throw(RuntimeError())
        self.assertEqual(reader.run_read(fake)['status'], 'STOP')
        self.assertEqual(fake.cleanup, ['destroy'])

    def test_execute_requires_review_and_exact_press_sites_directory(self):
        with self.assertRaises(reader.Refused):
            reader.main(['--execute-readonly'])


if __name__ == '__main__':
    unittest.main()
