"""A public feature flag remains readable on a valid cached bearer during an outage."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi.testclient import TestClient
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.assistant_mobile.composition import BearerTokenIdentity
from scr.integrations.assistant_mobile.routes import router
from scr.integrations.assistant_mobile.service import AssistantMobileService
from scr.integrations.frappe_rest.errors import FrappeUnavailable
from scr.shared.student_principal import StudentPrincipal
from test_mobile_image_epoch_auth_independent import Cache, Limiter
import test_retirement_http_barrier as fixture


class UnavailableAuthority:
    def introspect_token(self, token): raise FrappeUnavailable('unavailable')


class StatusTests(unittest.TestCase):
    setUp = fixture.HttpBarrierTests.setUp

    def test_cached_bearer_can_read_status_but_private_route_fails_closed(self):
        principal = StudentPrincipal(sub=self.owner, role='student', channel='mobile', client_id='client',
            expires_at=datetime.fromtimestamp(2000, timezone.utc))
        verifier = BearerIdentityVerifier(UnavailableAuthority(),
            policy=BearerVerificationPolicy(frozenset({'client'}),60,1), limiter=Limiter(),
            wall_clock=lambda:1000, positive_cache=Cache(principal))
        service = object.__new__(AssistantMobileService)
        service.verifier = BearerTokenIdentity(verifier)
        service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1,
                                            grounded_enabled=True, zone=timezone.utc)
        service.clock = lambda: datetime.now(timezone.utc)
        self.app.state.assistant_mobile_service = service; self.app.include_router(router)
        client = TestClient(self.app); headers = {'authorization':'Bearer token'}
        response = client.get('/v1/assistant/status', headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['message']['data']['assistant_grounded'])
        self.assertEqual(client.get('/v1/assistant/turns/123', headers=headers).status_code, 503)


if __name__ == '__main__': unittest.main()
