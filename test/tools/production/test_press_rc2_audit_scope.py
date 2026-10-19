"""Audit refuses embedded credentials before serializing source identities."""
import unittest
from unittest.mock import patch
from tools.production.press_rc2 import packet


class AuditScopeTests(unittest.TestCase):
    def test_credential_url_stops_before_other_reads(self):
        for url in ('https://token@github.com/Ali-Abdelhamid-Ali/raven_chat_bridge',
                    'https://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge?token=secret',
                    'https://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge#secret',
                    'http://github.com/Ali-Abdelhamid-Ali/raven_chat_bridge'):
            with self.subTest(url=url), patch.object(packet, 'bounded', return_value=[{'repository_url': url}]), patch.object(packet, 'exact', side_effect=AssertionError):
                with self.assertRaises(packet.Stop):
                    packet.audit_context(object())

    def test_audit_scope_has_no_script_or_credential_fields(self):
        from tools.production.press_rc2 import audit
        self.assertEqual(len(audit.QUERIES), 7)
        self.assertEqual(len(audit.DOCTYPES), 6)
        for _, field, _ in audit.QUERIES:
            self.assertNotIn(field, ('script', 'password', 'token'))
