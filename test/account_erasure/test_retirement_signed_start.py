"""A signed revocation outbox event atomically starts the retirement fence."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sqlalchemy import func, select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
import test_retirement_cache_receipt as fixture


class SignedStartTests(unittest.TestCase):
    setUp = fixture.ReceiptTests.setUp
    send = fixture.ReceiptTests.send

    def test_new_event_creates_operation_fence_receipt_once(self):
        body = dict(self.body, reference='retire-new-123', owner_user_id='new@example.org', identity_epoch='c'*64)
        self.assertEqual(self.send(body).status_code, 200)
        with self.factory() as session:
            operation = session.get(IdentityRetirementOperation, body['reference'])
            subject = session.get(IdentityRetirementSubject, {'site':'school','owner_user_id':body['owner_user_id']})
            receipt = session.get(RetirementCacheDrain, body['reference'])
            self.assertEqual((operation.owner_user_id, operation.identity_epoch, operation.state),
                             (body['owner_user_id'], body['identity_epoch'], 'accepted'))
            self.assertEqual(subject.active_reference, body['reference'])
            stamped = receipt.revoked_at
        self.assertEqual(self.send(body).status_code, 200)
        with self.factory() as session:
            self.assertEqual(session.get(RetirementCacheDrain, body['reference']).revoked_at, stamped)
            self.assertEqual(session.scalar(select(func.count()).select_from(RetirementCacheDrain)), 1)

    def test_invalid_or_untrusted_event_has_no_sql_effect(self):
        body = dict(self.body, reference='retire-new-123', owner_user_id='new@example.org', identity_epoch='c'*64)
        self.assertEqual(self.send(body, key=self.other).status_code, 401)
        self.assertEqual(self.send(body, key=self.site_key).status_code, 401)
        self.assertEqual(self.send(body, tamper=b'{}').status_code, 401)
        self.assertEqual(self.send(dict(body, identity_epoch='bad')).status_code, 400)
        self.assertEqual(self.send(dict(body, reference='bad')).status_code, 400)
        self.assertEqual(self.send(dict(body, owner_user_id='')).status_code, 400)
        with self.factory() as session:
            self.assertIsNone(session.get(IdentityRetirementOperation, body['reference']))
            self.assertIsNone(session.get(IdentityRetirementSubject, {'site':'school','owner_user_id':body['owner_user_id']}))
            self.assertEqual(session.scalar(select(func.count()).select_from(RetirementCacheDrain)), 0)

    def test_conflicting_reference_or_subject_rolls_back(self):
        self.assertEqual(self.send(dict(self.body, reference='another-ref-123')).status_code, 409)
        self.assertEqual(self.send(dict(self.body, owner_user_id='other@example.org')).status_code, 409)
        with self.factory() as session:
            self.assertIsNone(session.get(IdentityRetirementOperation, 'another-ref-123'))
            self.assertIsNone(session.get(IdentityRetirementSubject, {'site':'school','owner_user_id':'other@example.org'}))
            self.assertEqual(session.scalar(select(func.count()).select_from(RetirementCacheDrain)), 0)

    def test_receipt_write_failure_rolls_back_operation_and_fence(self):
        body = dict(self.body, reference='retire-new-123', owner_user_id='new@example.org', identity_epoch='c'*64)
        with patch('scr.stores.access.retirement_revocation_receipt.utc_timestamp', side_effect=RuntimeError('db error')):
            with self.assertRaises(RuntimeError): self.send(body)
        with self.factory() as session:
            self.assertIsNone(session.get(IdentityRetirementOperation, body['reference']))
            self.assertIsNone(session.get(IdentityRetirementSubject, {'site':'school','owner_user_id':body['owner_user_id']}))
            self.assertIsNone(session.get(RetirementCacheDrain, body['reference']))


if __name__ == '__main__': unittest.main()
