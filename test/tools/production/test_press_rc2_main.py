"""CLI cleanup and ambiguity proofs against isolated synthetic framework."""
import io
import json
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.production.press_rc2 import audit, packet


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

    def test_retired_phases_refuse_before_framework_import_or_receipt_write(self):
        for phase in ('register-source', 'prepare-build', 'start', 'monitor', 'cancel'):
            output = io.StringIO()
            with patch.object(packet.importlib, 'import_module', side_effect=AssertionError), \
                    patch.object(packet.receipts, 'reserve', side_effect=AssertionError), \
                    redirect_stdout(output):
                self.assertEqual(packet.main(['--phase', phase, '--root-reviewed']), 2)
            result = json.loads(output.getvalue())
            self.assertEqual(result['status'], 'RETIRED_NO_EXECUTION')
            self.assertFalse(result['retry'])
