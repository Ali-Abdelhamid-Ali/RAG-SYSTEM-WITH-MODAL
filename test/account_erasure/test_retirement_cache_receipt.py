"""Real signed receipt and persisted expiry, using local SQLite and synthetic keys."""
import json
from hashlib import sha256
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_cache_expiry import advance_cache_expiry
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_revocation_receipt import receive_oauth_revocation
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier


class Replay:
    def __init__(self): self.used = set()
    async def consume(self, *, key, ttl_seconds):
        if key in self.used: return False
        self.used.add(key); return True


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + self.tmp.name + '/db')
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci', lambda a,b: (a>b)-(a<b))
        for model in (IdentityRetirementSubject, IdentityRetirementOperation, RetirementCompletion, RetirementCacheDrain): model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.body = dict(site='school', owner_user_id='student@example.org', identity_epoch='a'*64,
                         reference='operation-123', state='oauth_revoked')
        with self.factory.begin() as session:
            start_retirement(session, **{k:self.body[k] for k in ('reference','site','owner_user_id','identity_epoch')})
        self.key = ServiceKey('admin-key', ServicePurpose.ADMIN, 'school', b'x'*32)
        self.other = ServiceKey('jobs-key', ServicePurpose.JOBS, 'school', b'y'*32)
        self.site_key = ServiceKey('other-key', ServicePurpose.ADMIN, 'other', b'z'*32)
        app = FastAPI()
        app.state.raven_service_auth_settings = ServiceAuthSettings('signed', 'isolated', 'testserver',
            (self.key,self.other,self.site_key), 'redis://localhost/0', allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store = Replay()
        @app.post('/receipt')
        async def receipt(request: Request):
            return await receive_oauth_revocation(request, session_factory=self.factory, expected_site='school')
        self.client = TestClient(app)
        self.barrier = RetirementWorkerBarrier(self.tmp.name, self.factory)

    def send(self, body=None, key=None, *, nonce=None, tamper=None):
        data = json.dumps(body or self.body, separators=(',', ':')).encode()
        request = ServiceAuthRequest('POST','http','testserver','/receipt','',{},data)
        headers = sign_http_request(request, key=key or self.key, owner_user_id=None, channel_id=None,
                                    nonce=nonce or uuid4().hex)
        return self.client.post('/receipt', content=tamper or data, headers=headers)

    def test_signature_scope_body_replay_and_binding(self):
        self.assertEqual(self.send(key=self.other).status_code, 401)
        self.assertEqual(self.send(key=self.site_key).status_code, 401)
        self.assertEqual(self.send(tamper=b'{}').status_code, 401)
        wrong = dict(self.body, identity_epoch='b'*64)
        self.assertEqual(self.send(wrong).status_code, 409)
        nonce = uuid4().hex
        response = self.send(nonce=nonce)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["body_sha256"], sha256(json.dumps(self.body, separators=(",", ":")).encode()).hexdigest())
        self.assertEqual(self.send(nonce=nonce).status_code, 401)
        self.assertEqual(self.send().status_code, 200)
        with self.factory() as session:
            receipt = session.get(RetirementCacheDrain, self.body['reference'])
            self.assertIsNotNone(receipt.revoked_at); self.assertIsNone(receipt.started_at)

    def test_expiry_is_persistent_and_requires_exclusive_barrier(self):
        self.assertEqual(self.send().status_code, 200)
        token = self.barrier.acquire_retirement(reference=self.body['reference'])
        try:
            self.assertEqual(advance_cache_expiry(self.factory, reference=self.body['reference'], barrier_token=token), 'cache_expiry_pending')
            with self.factory() as session:
                first = session.get(RetirementCacheDrain, self.body['reference']).not_before
            self.assertEqual(advance_cache_expiry(self.factory, reference=self.body['reference'], barrier_token=token), 'cache_expiry_pending')
            with self.factory.begin() as session:
                row = session.get(RetirementCacheDrain, self.body['reference'])
                self.assertEqual(row.not_before, first)
                self.assertEqual((row.not_before-row.started_at).total_seconds(), 3601)
                row.not_before = row.started_at - timedelta(seconds=1)
            self.assertEqual(advance_cache_expiry(self.factory, reference=self.body['reference'], barrier_token=token), 'cache_expired')
        finally: token.close()


if __name__ == '__main__': unittest.main()

class CacheGuardTests(unittest.TestCase):
    setUp = ReceiptTests.setUp
    def test_inflight_cache_writer_blocks_exclusive_and_late_writer_refused(self):
        site, owner = 'school', 'second@example.org'
        writer = self.barrier.acquire_worker(site=site, owner_user_id=owner, identity_epoch='c'*64)
        with self.factory.begin() as session:
            start_retirement(session, reference='second-123', site=site, owner_user_id=owner, identity_epoch='c'*64)
        self.assertIsNone(self.barrier.acquire_retirement(reference='second-123'))
        writer.close()
        exclusive = self.barrier.acquire_retirement(reference='second-123')
        try:
            self.assertIsNone(self.barrier.acquire_worker(site=site, owner_user_id=owner, identity_epoch='c'*64))
        finally: exclusive.close()
        self.assertIsNone(self.barrier.acquire_worker(site=site, owner_user_id=owner, identity_epoch='c'*64))

    def test_late_positive_cache_write_is_rejected(self):
        from test_mobile_image_epoch_auth_independent import Authority, Cache, Limiter
        from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy, MobileAuthUnavailable
        cache = Cache()
        verifier = BearerIdentityVerifier(Authority([True]), policy=BearerVerificationPolicy(frozenset({'client'}), 60, 1),
            limiter=Limiter(), wall_clock=lambda: 1000, positive_cache=cache,
            positive_cache_guard=lambda owner, epoch: self.barrier.acquire_worker(site='school', owner_user_id=owner, identity_epoch=epoch))
        with self.factory.begin() as session:
            start_retirement(session, reference='another-123', site='school', owner_user_id='user@example.invalid', identity_epoch='b'*64)
        with self.assertRaises(MobileAuthUnavailable): verifier.verify('opaque', client_ip='x')
        self.assertIsNone(cache.value)
