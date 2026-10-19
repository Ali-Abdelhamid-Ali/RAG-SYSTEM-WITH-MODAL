"""RC2 native stages tested with synthetic framework facades only."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.production.press_rc2 import audit, packet, receipts


class AuditFake:
    def __init__(self, overflow=False):
        self.calls = []
        self.overflow = overflow

    def get_hooks(self, key, default):
        return {}

    def get_all(self, doctype, **kwargs):
        self.calls.append((doctype, kwargs))
        if self.overflow:
            field = kwargs['fields'][1]
            return [{'name': 'rule', field: 'App Source'}] * 21
        return []


class PacketTests(unittest.TestCase):
    def test_default_plan_does_not_import_frappe(self):
        with patch.object(packet.importlib, 'import_module', side_effect=AssertionError), redirect_stdout(io.StringIO()):
            self.assertEqual(packet.main([]), 0)

    def test_audit_seven_metadata_queries_are_bounded_no_scripts(self):
        fake = AuditFake()
        result = audit.collect(fake, packet.require)
        self.assertTrue(result['zero_automations'])
        self.assertEqual(len(fake.calls), 7)
        for doctype, kwargs in fake.calls:
            self.assertEqual(kwargs['limit_page_length'], 21)
            self.assertEqual(len(kwargs['fields']), 2)
            self.assertNotIn('script', kwargs['fields'])
            self.assertIn('App Source', next(v[1] for v in kwargs['filters'].values() if isinstance(v, list) and v[0] == 'in'))

    def test_audit_overflow_refuses(self):
        with self.assertRaises(packet.Stop):
            audit.collect(AuditFake(True), packet.require)

    def test_changed_hook_refuses_before_write(self):
        with self.assertRaises(packet.Stop):
            audit.verify(AuditFake(), packet.require, 'different')

    def test_receipts_are_exclusive_private_and_atomic(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as tmp:
            os.chmod(tmp, 0o700)
            path = Path(tmp) / 'one.json'
            receipts.reserve(path, {'state': 'RESERVED'})
            with self.assertRaises(FileExistsError):
                receipts.reserve(path, {'state': 'retry'})
            receipts.update(path, {'state': 'COMMITTING_UNKNOWN_NO_RETRY'})
            self.assertEqual(receipts.read(path)['state'], 'COMMITTING_UNKNOWN_NO_RETRY')
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_receipts_reject_symlink_or_public_parent(self):
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as tmp:
            os.chmod(tmp, 0o755)
            with self.assertRaises(ValueError):
                receipts.reserve(Path(tmp) / 'one', {})
            os.chmod(tmp, 0o700)
            (Path(tmp) / 'link').symlink_to(Path(tmp) / 'one')
            with self.assertRaises(ValueError):
                receipts.reserve(Path(tmp) / 'link', {})

    def test_callback_proof_only_may_change_source_receipt_identity(self):
        a = {'target': 'fixed', 'callback_drain': {}}
        b = {'target': 'fixed', 'callback_drain': {'approved': True}}
        self.assertEqual(packet.identity_digest(a), packet.identity_digest(b))
        self.assertNotEqual(audit.digest(a), audit.digest(b))
        self.assertNotEqual(packet.identity_digest(a), packet.identity_digest(dict(a, target='drift')))

    def test_exact_candidate_rejects_other_app_advancement(self):
        baseline = [dict(app=f'app{i}', source=f'source{i}', release=f'release{i}', hash='a' * 40) for i in range(15)]
        rows = baseline + [dict(app=packet.APP, source='fresh', release='release-new', hash=packet.COMMIT)]
        packet.exact_candidate(rows, {'baseline': baseline}, 'fresh', 'release-new')
        changed = [dict(r) for r in rows]
        changed[2]['hash'] = 'b' * 40
        with self.assertRaises(packet.Stop):
            packet.exact_candidate(changed, {'baseline': baseline}, 'fresh', 'release-new')

    def source_case(self, head=packet.COMMIT, existing=False, commit_error=False):
        events = []
        source = SimpleNamespace(name='native-generated-not-assumed')
        source.poll_github = lambda: SimpleNamespace(status_code=200, json=lambda: {'commit': {'sha': head}})
        source.insert = lambda: events.append('insert')
        def commit():
            events.append('commit')
            if commit_error:
                raise ConnectionError('sensitive-native-error')
        def construct(data):
            self.assertEqual(data['branch'], packet.BRANCH)
            self.assertEqual(data['repository_url'], packet.REPOSITORY)
            self.assertEqual(data['enabled'], 0)
            events.append('construct')
            return source
        fake = SimpleNamespace(get_doc=construct, db=SimpleNamespace(commit=commit))
        spec = {'app_title': 'Raven Chat Bridge', 'team': 'team', 'version': 'Version 16', 'installation_id': 'installation', 'hooks_sha256': 'reviewed', 'preserved_sources': [{'name': 'source-old'}]}
        def matching(f, s):
            return [{'name': source.name}] if 'insert' in events or existing else []
        def record(state, **kwargs):
            events.append(state)
        with ExitStack() as stack:
            stack.enter_context(patch.object(packet, 'snapshot', return_value={}))
            stack.enter_context(patch.object(packet, 'matching_sources', side_effect=matching))
            stack.enter_context(patch.object(packet, 'bounded', return_value=[]))
            stack.enter_context(patch.object(packet, 'source_state'))
            stack.enter_context(patch.object(packet, 'release_state', return_value={'name': 'native-release'}))
            stack.enter_context(patch.object(audit, 'verify'))
            try:
                result = packet.register_source(fake, spec, record)
            except BaseException as error:
                return events, error
        return events, result

    def test_register_creates_one_native_disabled_source_no_forced_release(self):
        events, result = self.source_case()
        self.assertIsInstance(result, dict)
        self.assertEqual(events.count('insert'), 1)
        self.assertEqual(events.count('commit'), 1)
        self.assertTrue(result['callback_drain_required'])
        self.assertLess(events.index('COMMITTING_UNKNOWN_NO_RETRY'), events.index('commit'))

    def test_branch_drift_stops_before_insert(self):
        events, error = self.source_case(head='a' * 40)
        self.assertIsInstance(error, packet.Stop)
        self.assertNotIn('insert', events)
        self.assertNotIn('commit', events)

    def test_existing_source_stops_before_constructor_or_poll(self):
        events, error = self.source_case(existing=True)
        self.assertIsInstance(error, packet.Stop)
        self.assertEqual(events, [])

    def test_commit_error_preserves_ambiguous_phase_no_retry(self):
        events, error = self.source_case(commit_error=True)
        self.assertIsInstance(error, ConnectionError)
        self.assertEqual(events[-2:], ['COMMITTING_UNKNOWN_NO_RETRY', 'commit'])
        self.assertEqual(events.count('insert'), 1)

    def test_foreign_agent_job_is_not_cancellable(self):
        fake = SimpleNamespace(get_all=lambda *args, **kwargs: [{'name': 'foreign', 'reference_doctype': 'Deploy Candidate Build', 'reference_name': 'build-owned', 'server': 'different', 'server_type': 'Server', 'job_type': 'Run Remote Builder', 'status': 'Running'}])
        with self.assertRaises(packet.Stop):
            packet.jobs(fake, {'builder': 'owned-server'}, 'build-owned')

    def test_native_allowlist_rejects_arbitrary_paths_before_read(self):
        with self.assertRaises(packet.Stop):
            packet.verify_native({'native_sha256': {'/forbidden/site_config.json': 'unused'}})


if __name__ == '__main__':
    unittest.main()
