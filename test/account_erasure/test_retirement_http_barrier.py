"""Actual mobile admission and ASGI response-lifetime retirement fencing."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.assistant_mobile.routes import router
from scr.integrations.assistant_mobile.service import AssistantMobileService
from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware, acquire_http_identity
from scr.shared.student_principal import StudentPrincipal
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from test_mobile_image_epoch_auth_independent import Authority, Cache, Limiter
from unittest.mock import patch


class HttpBarrierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict('os.environ', RAVEN_LIBRARY_ORIGINAL_ROOT=self.tmp.name); self.env.start(); self.addCleanup(self.env.stop)
        engine = create_engine('sqlite:///' + self.tmp.name + '/db'); self.addCleanup(engine.dispose)
        @event.listens_for(engine, 'connect')
        def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion): model.__table__.create(engine)
        self.factory = sessionmaker(engine, expire_on_commit=False)
        self.barrier = RetirementWorkerBarrier(self.tmp.name, self.factory)
        self.owner, self.epoch = 'user@example.invalid', 'a'*64
        self.app = FastAPI(); self.app.add_middleware(RetirementHttpBarrierMiddleware)
        self.app.state.raven_chat_settings = SimpleNamespace(site='site')
        self.app.state.raven_chat_session_factory = self.factory
        self.app.state.retirement_http_barrier = self.barrier
        from scr.integrations.retirement_http_barrier import RetirementHttpAdmission
        self.app.state.retirement_http_admission = RetirementHttpAdmission()
        self.app.state.account_epoch_evidence = SimpleNamespace(account_evidence=lambda owner: SimpleNamespace(epoch=self.epoch))
        self.entered, self.release = threading.Event(), threading.Event()

    def retire(self):
        with self.factory.begin() as session:
            start_retirement(session, reference='operation-123', site='site', owner_user_id=self.owner, identity_epoch=self.epoch)
        self.assertIsNone(self.barrier.acquire_retirement(reference='operation-123'))

    def test_actual_turn_cache_hit_is_drained_and_late_request_refused(self):
        cached = StudentPrincipal(sub=self.owner, role='student', channel='mobile', client_id='client',
            expires_at=datetime.fromtimestamp(2000, timezone.utc), identity_epoch=self.epoch)
        authority = Authority([])
        verifier = BearerIdentityVerifier(authority, policy=BearerVerificationPolicy(frozenset({'client'}),60,1),
            limiter=Limiter(), wall_clock=lambda:1000, positive_cache=Cache(cached))
        service = object.__new__(AssistantMobileService)
        service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1, poll_after_seconds=1)
        async def identify(token, *, client_ip, require_epoch=False): return verifier.verify(token, client_ip=client_ip, require_epoch=require_epoch)
        async def turn(*args, **kwargs):
            self.entered.set(); await asyncio.to_thread(self.release.wait); return {'message': {'data': {}}}
        service.identify, service.turn = identify, turn
        self.app.state.assistant_mobile_service = service
        self.app.include_router(router)
        client = TestClient(self.app); results = []
        thread = threading.Thread(target=lambda: results.append(client.get('/v1/assistant/turns/123', headers={'authorization':'Bearer token'})))
        thread.start(); self.addCleanup(lambda: (self.release.set(), thread.join(2)))
        self.assertTrue(self.entered.wait(3)); self.retire()
        self.release.set(); thread.join(3)
        self.assertEqual(results[0].status_code, 200)
        late = client.get('/v1/assistant/turns/123', headers={'authorization':'Bearer token'})
        self.assertEqual(late.status_code, 503)
        self.assertEqual(authority.calls, [])
        token = self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()

    def test_stream_body_keeps_lease_until_asgi_completion(self):
        @self.app.get('/stream')
        async def stream(request: Request):
            await acquire_http_identity(request.scope, owner=self.owner, epoch=self.epoch)
            async def generate():
                self.entered.set(); await asyncio.to_thread(self.release.wait); yield b'done'
            return StreamingResponse(generate())
        results = []; client = TestClient(self.app)
        thread = threading.Thread(target=lambda: results.append(client.get('/stream')))
        thread.start(); self.addCleanup(lambda: (self.release.set(), thread.join(2)))
        self.assertTrue(self.entered.wait(3)); self.retire()
        self.release.set(); thread.join(3)
        self.assertEqual(results[0].content, b'done')
        token = self.barrier.acquire_retirement(reference='operation-123'); self.assertIsNotNone(token); token.close()

    def test_text_question_forwards_admitted_epoch_and_refuses_retired_owner(self):
        service = object.__new__(AssistantMobileService)
        service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1, poll_after_seconds=1)
        principal = StudentPrincipal(sub=self.owner, role='student', channel='mobile',
            client_id='client', expires_at=None, identity_epoch=self.epoch)
        calls = []
        async def identify(token, *, client_ip, require_epoch=False):
            self.assertTrue(require_epoch)
            return principal
        async def ask(owner, body, *, selections, identity_epoch=None):
            calls.append((owner, body, identity_epoch))
            return {'message': {'data': {'status': 'answered'}}}
        service.identify, service.ask = identify, ask
        service.selection_factory = lambda request: None
        self.app.state.assistant_mobile_service = service
        self.app.include_router(router)
        client = TestClient(self.app)
        headers = {'authorization': 'Bearer token', 'content-type': 'application/json'}
        self.assertEqual(client.post('/v1/assistant/ask', content=b'{"q":1}', headers=headers).status_code, 200)
        self.assertEqual(calls, [(self.owner, b'{"q":1}', self.epoch)])
        with self.factory.begin() as session:
            start_retirement(session, reference='operation-123', site='site',
                owner_user_id=self.owner, identity_epoch=self.epoch)
        self.assertEqual(client.post('/v1/assistant/ask', content=b'{"q":1}', headers=headers).status_code, 503)
        self.assertEqual(len(calls), 1)


    def test_configured_missing_admission_refuses_before_question_effect(self):
        self.app.state.retirement_http_configured = True
        self.app.state.retirement_http_admission = None
        service = object.__new__(AssistantMobileService)
        service.settings = SimpleNamespace(client_ip_header='', client_ip_trusted_hops=1, poll_after_seconds=1)
        principal = StudentPrincipal(sub=self.owner, role='student', channel='mobile',
            client_id='client', expires_at=None, identity_epoch=self.epoch)
        calls = []
        async def identify(token, *, client_ip, require_epoch=False): return principal
        async def ask(*args, **kwargs): calls.append(True); return {}
        service.identify, service.ask = identify, ask
        service.selection_factory = lambda request: None
        self.app.state.assistant_mobile_service = service
        self.app.include_router(router)
        with TestClient(self.app) as client:
            response = client.post('/v1/assistant/ask', content=b'{"q":1}',
                                   headers={'authorization':'Bearer token', 'content-type':'application/json'})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(calls, [])


if __name__ == '__main__': unittest.main()
