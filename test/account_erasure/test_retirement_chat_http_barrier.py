"""The real web bearer middleware holds the lease around the downstream app."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi.testclient import TestClient
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.chat_access import ChatBearerGateMiddleware
from scr.integrations.chat_bearer_composition import FrappeBearerChatAuthenticator
from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware
from scr.shared.student_principal import StudentPrincipal
from test_mobile_image_epoch_auth_independent import Authority, Cache, Limiter
import test_retirement_http_barrier as fixture


class ChatHttpBarrierTests(unittest.TestCase):
    setUp = fixture.HttpBarrierTests.setUp
    retire = fixture.HttpBarrierTests.retire

    def test_chat_bearer_cache_hit_is_drained_and_rejected_late(self):
        cached = StudentPrincipal(sub=self.owner, role='student', channel='web', client_id='client',
            expires_at=datetime.fromtimestamp(2000, timezone.utc), identity_epoch=self.epoch)
        authority = Authority([])
        verifier = BearerIdentityVerifier(authority, policy=BearerVerificationPolicy(frozenset({'client'}),60,1,channel='web'),
            limiter=Limiter(), wall_clock=lambda:1000, positive_cache=Cache(cached))
        self.app.state.chat_api_bearer_auth = True
        self.app.state.chat_bearer_authenticator = FrappeBearerChatAuthenticator(verifier, self.factory, max_channels=10, require_epoch=True)
        # Last added middleware is outermost.
        self.app.add_middleware(ChatBearerGateMiddleware)
        self.app.add_middleware(RetirementHttpBarrierMiddleware)
        @self.app.get('/v1/chats/one')
        async def endpoint():
            self.entered.set(); await asyncio.to_thread(self.release.wait); return {'ok': True}
        client = TestClient(self.app); results = []
        thread = threading.Thread(target=lambda: results.append(client.get('/v1/chats/one', headers={'authorization':'Bearer token'})))
        thread.start(); self.addCleanup(lambda: (self.release.set(), thread.join(2)))
        self.assertTrue(self.entered.wait(3)); self.retire()
        self.release.set(); thread.join(3)
        self.assertEqual(results[0].status_code, 200)
        self.assertEqual(client.get('/v1/chats/one', headers={'authorization':'Bearer token'}).status_code, 503)
        self.assertEqual(authority.calls, [])


if __name__ == '__main__': unittest.main()
