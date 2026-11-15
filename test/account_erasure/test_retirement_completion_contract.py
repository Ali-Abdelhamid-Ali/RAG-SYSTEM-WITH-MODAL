"""Terminal proofs must not turn a changed binding into a successful retry."""
from dataclasses import asdict
from hashlib import sha256
import unittest
from scr.stores.access.retirement_completion_contract import (
    CompletionCommand, retired_epoch_digest, retirement_binding_digest)


class CompletionContractTest(unittest.TestCase):
    def setUp(self):
        self.command = CompletionCommand(site='college.invalid', reference='operation-123',
            ready_digest='a' * 64, college_completion_digest='b' * 64,
            retained_user_name='retired-' + 'c' * 32 + '@account.invalid')

    def test_exact_binding_and_response_hash(self):
        raw = self.command.wire_bytes()
        parsed = CompletionCommand.parse(asdict(self.command), expected_site=self.command.site)
        result = parsed.response(request_body=raw)
        self.assertIs(result['account_deletion_complete'], True)
        self.assertEqual(result['request_sha256'], sha256(raw).hexdigest())
        self.assertEqual(result['ready_digest'], self.command.ready_digest)
        self.assertEqual(result['college_completion_digest'], self.command.college_completion_digest)

    def test_site_additional_field_and_invalid_alias_refuse(self):
        for body in (dict(asdict(self.command), site='other.invalid'),
                     dict(asdict(self.command), owner_user_id='private@example.invalid'),
                     dict(asdict(self.command), retained_user_name='student@example.invalid')):
            with self.subTest(body_fields=sorted(body)):
                with self.assertRaises(ValueError):
                    CompletionCommand.parse(body, expected_site=self.command.site)

    def test_epoch_denial_fingerprint_is_distinct_for_new_incarnation(self):
        first = retired_epoch_digest(self.command.site, '1' * 64)
        second = retired_epoch_digest(self.command.site, '2' * 64)
        self.assertNotEqual(first, second)
        self.assertEqual(first, retired_epoch_digest(self.command.site, '1' * 64))

    def test_operation_binding_keeps_site_owner_epoch_and_reference_separate(self):
        values = dict(reference='operation-123', site='college.invalid',
                      owner_user_id='student@example.invalid', identity_epoch='1' * 64)
        original = retirement_binding_digest(**values)
        for name, changed in (('reference', 'operation-124'), ('site', 'other.invalid'),
                              ('owner_user_id', 'other@example.invalid'), ('identity_epoch', '2' * 64)):
            with self.subTest(changed_field=name):
                self.assertNotEqual(original, retirement_binding_digest(**dict(values, **{name: changed})))
