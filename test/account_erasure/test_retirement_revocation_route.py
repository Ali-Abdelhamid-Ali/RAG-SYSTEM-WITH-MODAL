"""Exercise the mounted signed ADMIN route and retired legacy contract."""
import json
import unittest
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scr.shared.service_auth import ServiceAuthRequest, sign_http_request
from scr.stores.access.identity_retirement import install_identity_retirement_route
from scr.stores.access.retirement_revocation_route import REVOCATION_PATH, install_retirement_revocation_route
import test_retirement_cache_receipt as receipt_fixture


class InstalledRouteTests(unittest.TestCase):
    def setUp(self):
        receipt_fixture.ReceiptTests.setUp(self)
        app = FastAPI()
        app.state.raven_chat_settings = SimpleNamespace(site='school')
        app.state.raven_chat_session_factory = self.factory
        app.state.raven_service_auth_settings = self.client.app.state.raven_service_auth_settings
        app.state.raven_service_auth_replay_store = receipt_fixture.Replay()
        install_identity_retirement_route(app)
        install_retirement_revocation_route(app)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def signed(self, path, body=None, *, key=None, nonce=None, tamper=None):
        data = json.dumps(self.body if body is None else body, separators=(',', ':')).encode()
        request = ServiceAuthRequest('POST', 'http', 'testserver', path, '', {}, data)
        headers = sign_http_request(request, key=key or self.key, owner_user_id=None, channel_id=None,
                                    nonce=nonce or uuid4().hex)
        return self.client.post(path, content=data if tamper is None else tamper, headers=headers)

    def test_installed_receipt_signature_replay_conflict_and_digest(self):
        self.assertEqual(self.signed(REVOCATION_PATH, key=self.other).status_code, 401)
        self.assertEqual(self.signed(REVOCATION_PATH, tamper=b'{}').status_code, 401)
        self.assertEqual(self.signed(REVOCATION_PATH, dict(self.body, identity_epoch='b'*64)).status_code, 409)
        nonce = uuid4().hex
        response = self.signed(REVOCATION_PATH, nonce=nonce)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['body_sha256'], sha256(json.dumps(self.body, separators=(',', ':')).encode()).hexdigest())
        self.assertEqual(self.signed(REVOCATION_PATH, nonce=nonce).status_code, 401)
        self.assertEqual(self.signed(REVOCATION_PATH).status_code, 200)

    def test_missing_runtime_and_schema_fail_without_body_data(self):
        app = self.client.app
        app.state.raven_chat_session_factory = None
        response = self.signed(REVOCATION_PATH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(self.body['owner_user_id'], response.text)
        engine = create_engine('sqlite:///' + self.tmp.name + '/empty')
        self.addCleanup(engine.dispose)
        app.state.raven_chat_session_factory = sessionmaker(engine)
        response = self.signed(REVOCATION_PATH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(self.body['owner_user_id'], response.text)

    def test_legacy_authenticated_refusal_does_not_call_sql(self):
        with patch('scr.stores.access.identity_retirement.apply_confirmed_identity_retirement') as purge:
            response = self.signed('/v1/admin/identity-retirements', {'state': 'retired'})
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json()['detail'], 'retirement_endpoint_disabled')
        purge.assert_not_called()


class ActualFactoryRouteTests(unittest.TestCase):
    def setUp(self):
        receipt_fixture.ReceiptTests.setUp(self)

    def test_both_factories_mount_and_accept_signed_receipt(self):
        import os
        from unittest.mock import patch
        from test.scr.test_main import create_app, _admin_signed_app, _asgi_post
        from test.scr.integrations.test_raven_chat_app import _standalone_app, _standalone_admin_posture, _standalone_asgi_post
        from sqlalchemy import select
        from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
        from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
        with patch.dict(os.environ, {'RAVEN_INTEGRATION_MODE': 'legacy_bridge',
                                     'LEGACY_BRIDGE_ROUTES_ENABLED': 'false'}, clear=False):
            for factory, posture, send in ((create_app, _admin_signed_app, _asgi_post),
                                          (_standalone_app, _standalone_admin_posture, _standalone_asgi_post)):
                with self.subTest(factory=factory.__name__):
                    reference = 'factory-' + uuid4().hex
                    body = dict(self.body, site='raven.localhost', reference=reference,
                                owner_user_id=uuid4().hex + '@example.invalid')
                    payload = json.dumps(body, separators=(',', ':')).encode()
                    app = factory()
                    key = posture(app, session_factory=self.factory)
                    for attempt in range(2):
                        request = ServiceAuthRequest('POST', 'http', 'rag-chat-api:8080', REVOCATION_PATH, '', {}, payload)
                        signed = sign_http_request(request, key=key, owner_user_id=None, channel_id=None, nonce=uuid4().hex)
                        status, response = send(app, REVOCATION_PATH, payload, {'content-type': 'application/json', **signed})
                        self.assertEqual(status, 200, response)
                        self.assertEqual(json.loads(response)['status'], 'revocation_acknowledged')
                        with self.factory() as session:
                            operation = session.get(IdentityRetirementOperation, reference)
                            receipt = session.get(RetirementCacheDrain, reference)
                            subject = session.scalar(select(IdentityRetirementSubject).where(
                                IdentityRetirementSubject.active_reference == reference))
                            self.assertIsNotNone(operation); self.assertIsNotNone(subject); self.assertIsNotNone(receipt)
                            if attempt == 0: revoked = receipt.revoked_at
                            else: self.assertEqual(receipt.revoked_at, revoked)
                            self.assertEqual(len(session.scalars(select(RetirementCacheDrain).where(
                                RetirementCacheDrain.reference == reference)).all()), 1)
