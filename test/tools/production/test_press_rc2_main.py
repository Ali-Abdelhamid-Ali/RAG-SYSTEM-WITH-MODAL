"""CLI cleanup and ambiguity proofs against isolated synthetic framework."""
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


class MainTests(unittest.TestCase):
    def fake(self):
        events = []
        value = SimpleNamespace(
            init=lambda **kwargs: events.append('init'),
            connect=lambda: events.append('connect'),
            set_user=lambda name: events.append('user'),
            destroy=lambda: events.append('destroy'),
            db=SimpleNamespace(rollback=lambda: events.append('rollback')))
        return value, events

    def test_active_automation_stops_read_without_context_or_write(self):
        fake, events = self.fake()
        output = io.StringIO()
        with ExitStack() as stack:
            stack.enter_context(patch.object(packet, 'package_hash', return_value='package'))
            stack.enter_context(patch.object(packet.reader, 'SITES', Path.cwd()))
            stack.enter_context(patch.object(packet.importlib, 'import_module', return_value=fake))
            stack.enter_context(patch.object(audit, 'collect', return_value={'zero_automations': False, 'automation_counts': {'Server Script': 1}}))
            stack.enter_context(patch.object(packet, 'audit_context', side_effect=AssertionError))
            stack.enter_context(redirect_stdout(output))
            self.assertEqual(packet.main(['--phase', 'audit', '--root-reviewed', '--approved-package-sha256', 'package']), 2)
        result = json.loads(output.getvalue())
        self.assertEqual(result['status'], 'STOP_NO_RETRY')
        self.assertEqual(result['result']['automation_counts'], {'Server Script': 1})
        self.assertEqual(events, ['init', 'connect', 'user', 'rollback', 'destroy'])

    def test_ambiguous_commit_is_durable_no_retry_and_exception_is_sanitized(self):
        fake, events = self.fake()
        def ambiguous(frappe, spec, record):
            record('COMMITTING_UNKNOWN_NO_RETRY', source='native-source', release='native-release')
            raise ConnectionError('native exception contains secret credential')
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            spec = {'target': 'synthetic'}
            specpath = Path(tmp) / 'spec.json'
            specpath.write_text(json.dumps(spec))
            receipt = Path(tmp) / 'receipt.json'
            args = ['--phase', 'register-source', '--root-reviewed', '--approved-package-sha256', 'package', '--spec', str(specpath), '--spec-sha256', audit.digest(spec), '--receipt', str(receipt)]
            output = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(patch.object(packet, 'package_hash', return_value='package'))
                stack.enter_context(patch.object(packet.reader, 'SITES', Path.cwd()))
                stack.enter_context(patch.object(packet, 'verify_spec'))
                stack.enter_context(patch.object(packet, 'verify_native'))
                stack.enter_context(patch.object(audit, 'verify'))
                stack.enter_context(patch.object(packet.importlib, 'import_module', return_value=fake))
                stack.enter_context(patch.object(packet, 'register_source', side_effect=ambiguous))
                stack.enter_context(redirect_stdout(output))
                # Hook digest is consumed by the outer guard even in synthetic specs.
                spec['hooks_sha256'] = 'synthetic'
                specpath.write_text(json.dumps(spec))
                args[args.index('--spec-sha256') + 1] = audit.digest(spec)
                self.assertEqual(packet.main(args), 2)
                count = len(events)
                with self.assertRaises(FileExistsError):
                    packet.main(args)
                self.assertEqual(len(events), count)
            value = json.loads(output.getvalue())
            self.assertTrue(value['outcome_unknown'])
            self.assertNotIn('credential', output.getvalue())
            self.assertEqual(receipts.read(receipt)['state'], 'COMMITTING_UNKNOWN_NO_RETRY')
            self.assertEqual(events[-2:], ['rollback', 'destroy'])
