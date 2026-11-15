"""Frappe's real signed delivery reaches the standalone app and durable local SQL.

Synthetic data only; no OAuth revocation, external HTTP, or production store.
"""
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker

from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.stores.access.retirement_revocation_route import REVOCATION_PATH
from test.scr.integrations import test_raven_chat_app as app_fixture


class RevocationCrossServiceTest(unittest.TestCase):
    def setUp(self):
        source = os.environ.get('EYE_COLLEGE_SOURCE')
        if not source or not Path(source, 'eye_college').is_dir():
            self.skipTest('Set EYE_COLLEGE_SOURCE to the Frappe app checkout')
        self.env = patch.dict(os.environ, {'RAVEN_INTEGRATION_MODE': 'legacy_bridge'})
        self.env.start(); self.addCleanup(self.env.stop)
        path = patch.object(sys, 'path', [str(Path(source)), *sys.path])
        path.start(); self.addCleanup(path.stop)
        # Restore Frappe and imported eye_college modules on cleanup, including
        # their previous values if another test imported them first.
        stub = types.ModuleType('eye_college.account_deletion_revocation')
        stub.DOCTYPE = 'Account Deletion Revocation Outbox'
        modules = patch.dict(sys.modules, {'frappe': types.ModuleType('frappe'), stub.__name__: stub})
        modules.start(); self.addCleanup(modules.stop)
        for name in list(sys.modules):
            if (name == 'eye_college' or name.startswith('eye_college.')) and name != stub.__name__:
                sys.modules.pop(name)
        delivery = importlib.import_module('eye_college.account_deletion_revocation_delivery')
        signer = importlib.import_module('eye_college.account_deletion_admin_signer')
        self.RevocationDelivery = delivery.RevocationDelivery
        self.Endpoint = delivery.TrustedRevocationEndpoint
        self.signer = signer.AdminRevocationSigner(signer.AdminSigningKey('admin-a', 'raven.localhost', b'a'*32))
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + self.tmp.name + '/receipt.sqlite')
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(conn, _):
            conn.create_collation('utf8mb4_unicode_ci', lambda a, b: (a > b) - (a < b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, RetirementCacheDrain):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        app = app_fixture._standalone_app()
        app_fixture._standalone_admin_posture(app, session_factory=self.factory)
        self.client = TestClient(app, base_url='https://rag-chat-api:8080')
        self.addCleanup(self.client.close)
        self.event = {'event_reference': 'retire-test-123', 'request_reference': 'request-123',
                      'site': 'raven.localhost', 'owner_user_id': 'student@example.invalid',
                      'identity_epoch': 'a'*64, 'state': 'oauth_revoked'}
        self.bodies = []
        self.alter = None

    def delivery(self):
        outer = self
        class Http:
            def post(self, url, **kwargs):
                outer.assertTrue(kwargs['verify']); outer.assertFalse(kwargs['allow_redirects'])
                response = outer.client.post(url, content=kwargs['data'], headers=kwargs['headers'])
                outer.assertEqual(response.status_code, 200, response.text)
                result = response.json()
                if outer.alter: result[outer.alter] = 'incorrect'
                outer.bodies.append((kwargs['data'], kwargs['headers']))
                class Response:
                    status_code = response.status_code
                    def __enter__(self): return self
                    def __exit__(self, *_): pass
                    def iter_content(self, chunk_size): yield json.dumps(result).encode()
                return Response()
        endpoint = self.Endpoint('https://rag-chat-api:8080'+REVOCATION_PATH, 'raven.localhost')
        return self.RevocationDelivery(endpoint=endpoint, signer=self.signer, http=Http())

    def test_signed_delivery_creates_one_fence_and_receipt_on_retry(self):
        delivery = self.delivery()
        self.assertIsNone(delivery._send_after_commit(self.event))
        with self.factory() as session:
            receipt = session.get(RetirementCacheDrain, self.event['event_reference'])
            stamp = receipt.revoked_at
        self.assertIsNone(delivery._send_after_commit(self.event))
        self.assertEqual(self.bodies[0][0], self.bodies[1][0])
        self.assertNotEqual(self.bodies[0][1]['Signature-Input'], self.bodies[1][1]['Signature-Input'])
        with self.factory() as session:
            operation = session.get(IdentityRetirementOperation, self.event['event_reference'])
            subject = session.get(IdentityRetirementSubject, {'site': self.event['site'],
                                  'owner_user_id': self.event['owner_user_id']})
            receipt = session.get(RetirementCacheDrain, self.event['event_reference'])
            self.assertEqual((operation.state, operation.identity_epoch), ('accepted', self.event['identity_epoch']))
            self.assertEqual(subject.active_reference, self.event['event_reference'])
            self.assertEqual(receipt.revoked_at, stamp)
            self.assertEqual(session.scalar(select(func.count()).select_from(RetirementCacheDrain)), 1)

    def test_wrong_reference_or_hash_is_rejected_even_on_http_200(self):
        for field in ('reference', 'body_sha256'):
            with self.subTest(field=field):
                self.alter = field
                with self.assertRaisesRegex(RuntimeError, 'acknowledgement does not match'):
                    self.delivery()._send_after_commit(self.event)


if __name__ == '__main__':
    unittest.main()
