"""Real College signed clients reach both RAG factories; synthetic stores only."""
import importlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from test_retirement_raven_routes_cross_service import ASGIHTTP
import test_retirement_raven_export as raven_fixture


class TerminalCrossServiceTest(SyntheticSQLFinalizerFixture):
    def setUp(self):
        source = os.environ.get('EYE_COLLEGE_SOURCE')
        if not source or not Path(source, 'eye_college').is_dir():
            self.skipTest('Set EYE_COLLEGE_SOURCE for cross-service contracts')
        def college_modules():
            return {name: value for name, value in sys.modules.items()
                    if name == 'eye_college' or name.startswith('eye_college.')}
        previous = college_modules()
        for name in previous: sys.modules.pop(name)
        def restore_modules():
            for name in college_modules(): sys.modules.pop(name)
            sys.modules.update(previous)
        self.addCleanup(restore_modules)
        path = patch.object(sys, 'path', [str(Path(source)), *sys.path])
        path.start(); self.addCleanup(path.stop)
        signer = importlib.import_module('eye_college.account_deletion_admin_signer')
        self.signer = signer.AdminRevocationSigner(signer.AdminSigningKey('admin', 'site', b'x'*32))
        self.Endpoint = importlib.import_module('eye_college.account_deletion_admin_http').TrustedRevocationEndpoint
        self.Readiness = importlib.import_module('eye_college.account_deletion_terminal_readiness').RetirementReadinessClient
        self.Delivery = importlib.import_module('eye_college.account_deletion_terminal_transport').TerminalCompletionDelivery
        super().setUp()
        self.run_final()
        self.token.close()

    def test_signed_readiness_completion_and_replay_both_factories(self):
        from test.scr.test_main import create_app
        from test.scr.integrations.test_raven_chat_app import _standalone_app
        with patch.dict(os.environ, {'RAVEN_INTEGRATION_MODE':'legacy_bridge',
                                     'LEGACY_BRIDGE_ROUTES_ENABLED':'false'}):
            for build in (create_app, _standalone_app):
                with self.subTest(factory=build.__name__):
                    app = build()
                    app.state.raven_chat_settings = SimpleNamespace(site='site')
                    app.state.raven_chat_session_factory = self.factory
                    app.state.retirement_http_barrier = self.barrier
                    key = ServiceKey('admin', ServicePurpose.ADMIN, 'site', b'x'*32)
                    app.state.raven_service_auth_settings = ServiceAuthSettings('signed', 'isolated', 'testserver',
                        (key,), 'redis://localhost/0', allow_insecure_same_host_http=True)
                    app.state.raven_service_auth_replay_store = raven_fixture.Replay()
                    client = TestClient(app, base_url='https://testserver')
                    self.addCleanup(client.close)
                    http = ASGIHTTP(client)
                    self.assertEqual(client.post('/v1/admin/retirement-status', content=b'{}').status_code, 401)
                    readiness = self.Readiness(endpoint=self.Endpoint('https://testserver/v1/admin/retirement-status', 'site'),
                                               signer=self.signer, http=http)
                    ready = readiness.read(site='site', reference='operation-123',
                                           owner_user_id=self.owner, identity_epoch=self.epoch)
                    delivery = self.Delivery(endpoint=self.Endpoint('https://testserver/v1/admin/retirement-completions', 'site'),
                                             signer=self.signer, http=http)
                    params = dict(site='site', reference='operation-123', ready_digest=ready.ready_digest,
                        college_completion_digest='d'*64, retained_user_name='retired-'+'c'*32+'@account.invalid')
                    digest = delivery.send(**params)
                    self.assertEqual(delivery.send(**params), digest)
                    with self.factory() as session:
                        row = session.get(RetirementCompletion, 'operation-123')
                        self.assertEqual((row.state, row.request_sha256), ('complete', digest))
                        self.assertIsNone(session.get(IdentityRetirementOperation, 'operation-123'))
