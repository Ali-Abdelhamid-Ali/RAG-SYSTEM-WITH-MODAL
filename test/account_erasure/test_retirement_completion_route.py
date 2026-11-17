"""The installed route requires signed ADMIN binding before terminal erasure."""
import json
from dataclasses import asdict
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_completion_contract import COMPLETION_PATH
from scr.stores.access.retirement_status import install_retirement_status_route
from test_retirement_completion_execute import TerminalExecutionFixture
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from test_retirement_cache_receipt import Replay


class CompletionRouteTest(TerminalExecutionFixture):
    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.state.raven_chat_settings = SimpleNamespace(site='site')
        app.state.raven_chat_session_factory = self.factory
        app.state.retirement_http_barrier = self.barrier
        app.state.retirement_erasure_ports = create_erasure_ports()
        self.key = ServiceKey('admin', ServicePurpose.ADMIN, 'site', b'x' * 32)
        self.other = ServiceKey('jobs', ServicePurpose.JOBS, 'site', b'y' * 32)
        app.state.raven_service_auth_settings = ServiceAuthSettings('signed', 'isolated', 'testserver',
            (self.key, self.other), 'redis://localhost/0', allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store = Replay()
        install_retirement_status_route(app)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def send(self, value=None, *, key=None, nonce=None, tamper=None):
        data = self.command.wire_bytes() if value is None else json.dumps(value).encode()
        request = ServiceAuthRequest('POST', 'http', 'testserver', COMPLETION_PATH, '', {}, data)
        headers = sign_http_request(request, key=key or self.key,
            owner_user_id=None, channel_id=None, nonce=nonce or uuid4().hex)
        return self.client.post(COMPLETION_PATH, content=data if tamper is None else tamper, headers=headers)

    def test_unsigned_wrong_purpose_and_tampered_request_never_prune(self):
        self.assertEqual(self.client.post(COMPLETION_PATH, content=self.command.wire_bytes()).status_code, 401)
        self.assertEqual(self.send(key=self.other).status_code, 401)
        self.assertEqual(self.send(tamper=b'{}').status_code, 401)
        with self.factory() as session:
            self.assertIsNotNone(session.get(IdentityRetirementOperation, self.command.reference))

    def test_signed_terminal_and_fresh_nonce_replay(self):
        nonce = uuid4().hex
        response = self.send(nonce=nonce)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), self.command.response(request_body=self.command.wire_bytes()))
        self.assertEqual(self.send(nonce=nonce).status_code, 401)
        self.assertEqual(self.send().json(), response.json())
        self.assertNotIn(self.owner, response.text)
        self.assertNotIn(self.epoch, response.text)

    def test_wrong_scope_extra_fields_and_digest_are_refused(self):
        body = asdict(self.command)
        self.assertEqual(self.send(dict(body, site='other')).status_code, 400)
        self.assertEqual(self.send(dict(body, owner_user_id=self.owner)).status_code, 400)
        self.assertEqual(self.send(dict(body, ready_digest='b' * 64)).status_code, 409)

    def test_missing_barrier_returns_unavailable(self):
        self.client.app.state.retirement_http_barrier = None
        response = self.send()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(self.owner, response.text)
