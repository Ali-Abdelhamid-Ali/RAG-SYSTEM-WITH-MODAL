"""Signed, paged Raven job-manifest export with a real local shared barrier."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.integrations.retirement_http_barrier import RetirementHttpAdmission
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware, acquire_http_identity
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_operation import start_retirement
from scr.stores.access.retirement_raven_export import export_raven_manifest
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from test_retirement_cache_receipt import Replay


class RavenExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine('sqlite:///' + self.tmp.name + '/db'); self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine, 'connect')
        def collation(conn, _): conn.create_collation('utf8mb4_unicode_ci',lambda a,b:(a>b)-(a<b))
        for model in (IdentityRetirementSubject,IdentityRetirementOperation, RetirementCompletion,RagChatJob,RetirementRavenManifest,MobileAssistantTurn):
            model.__table__.create(self.engine)
        self.factory = sessionmaker(self.engine,expire_on_commit=False)
        self.barrier = RetirementWorkerBarrier(self.tmp.name,self.factory)
        self.owner, self.epoch = 'student@example.org', 'a'*64
        self.key = ServiceKey('admin',ServicePurpose.ADMIN,'site',b'x'*32)
        self.other = ServiceKey('jobs',ServicePurpose.JOBS,'site',b'y'*32)
        self.other_site = ServiceKey('other',ServicePurpose.ADMIN,'elsewhere',b'z'*32)
        self.body = dict(site='site',owner_user_id=self.owner,identity_epoch=self.epoch,
                         reference='operation-123',limit=50,cursor=None)
        self.client = self.make_client()

    def make_client(self):
        app = FastAPI(); app.add_middleware(RetirementHttpBarrierMiddleware)
        app.state.raven_service_auth_settings = ServiceAuthSettings('signed','isolated','testserver',
            (self.key,self.other,self.other_site),'redis://localhost/0',allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store = Replay()
        app.state.raven_chat_settings = SimpleNamespace(site='site')
        app.state.raven_chat_session_factory = self.factory; app.state.retirement_http_barrier = self.barrier; app.state.retirement_http_admission = RetirementHttpAdmission()
        @app.post('/manifest')
        async def manifest(request: Request):
            return await export_raven_manifest(request,session_factory=self.factory,expected_site='site',worker_barrier=self.barrier,job_data=RetirementJobData())
        self.app = app
        return TestClient(app)

    def start(self):
        with self.factory.begin() as session:
            start_retirement(session,reference='operation-123',site='site',owner_user_id=self.owner,identity_epoch=self.epoch)

    def send(self, body=None, *, key=None, nonce=None, tamper=None):
        data = json.dumps(body or self.body,separators=(',',':')).encode()
        req = ServiceAuthRequest('POST','http','testserver','/manifest','',{},data)
        headers = sign_http_request(req,key=key or self.key,owner_user_id=None,channel_id=None,nonce=nonce or uuid4().hex)
        return self.client.post('/manifest',content=tamper or data,headers=headers)

    def test_two_pages_stable_digest_and_restart_new_nonce(self):
        with self.factory.begin() as session:
            for i in range(51):
                ident = uuid4()
                session.add(RagChatJob(id=ident,job_key=ident.hex,kind='answer',owner_user_id=self.owner,
                    owner_identity_epoch=self.epoch,site='site',channel_id='channel',question_message_id=f'q-{i}'))
        self.start()
        first = self.send().json()
        self.assertEqual((first['version'],first['scope'],len(first['items'])),(2,'known_physical_or_unclassified_references',50))
        self.assertIsNotNone(first['next_cursor'])
        self.client = self.make_client()  # New process composition, durable SQL state.
        second = self.send(dict(self.body,cursor=first['next_cursor'])).json()
        self.assertEqual(len(second['items']),1); self.assertIsNone(second['next_cursor'])
        self.assertEqual(first['manifest_digest'],second['manifest_digest'])
        self.assertEqual(len({item['job_id'] for item in first['items'] + second['items']}),51)
        with self.factory() as session: self.assertEqual(session.scalar(select(func.count()).select_from(RetirementRavenManifest)),51)

    def test_changed_job_and_unknown_cursor_refuse_export(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident,job_key=ident.hex,kind='answer',owner_user_id=self.owner,
                owner_identity_epoch=self.epoch,site='site',channel_id='channel',question_message_id='question'))
        self.start()
        self.assertEqual(self.send().status_code,200)
        self.assertEqual(self.send(dict(self.body,cursor=str(uuid4()))).status_code,409)
        with self.factory.begin() as session:
            session.get(RagChatJob,ident).raven_reply_message_id = 'changed'
        self.assertEqual(self.send().status_code,409)
        with self.factory() as session:
            self.assertIsNone(session.get(RetirementRavenManifest,('operation-123',str(ident))).raven_reply_message_id)

    def test_wrong_signature_claims_limits_and_replay(self):
        self.start()
        self.assertEqual(self.send(key=self.other).status_code,401)
        self.assertEqual(self.send(key=self.other_site).status_code,401)
        self.assertEqual(self.send(tamper=b'{}').status_code,401)
        self.assertEqual(self.send(dict(self.body,owner_user_id='other@example.org')).status_code,409)
        self.assertEqual(self.send(dict(self.body,identity_epoch='b'*64)).status_code,409)
        self.assertEqual(self.send(dict(self.body,site='wrong')).status_code,400)
        self.assertEqual(self.send(dict(self.body,limit=51)).status_code,400)
        nonce = uuid4().hex
        self.assertEqual(self.send(nonce=nonce).status_code,200)
        self.assertEqual(self.send(nonce=nonce).status_code,401)
        with self.factory() as session: self.assertEqual(session.scalar(select(func.count()).select_from(RetirementRavenManifest)),0)

    def test_active_worker_means_no_export_or_staging(self):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident,job_key=ident.hex,kind='answer',owner_user_id=self.owner,
                owner_identity_epoch=self.epoch,site='site',channel_id='channel',question_message_id='question'))
        worker = self.barrier.acquire_worker(site='site',owner_user_id=self.owner,identity_epoch=self.epoch)
        self.start()
        try:
            self.assertEqual(self.send().status_code,503)
            with self.factory() as session: self.assertEqual(session.scalar(select(func.count()).select_from(RetirementRavenManifest)),0)
        finally: worker.close()
        self.assertEqual(self.send().status_code,200)
        with self.factory() as session: self.assertEqual(session.scalar(select(func.count()).select_from(RetirementRavenManifest)),1)

    def test_active_http_request_means_no_export(self):
        entered, release = threading.Event(), threading.Event()
        @self.app.get('/private')
        async def private(request: Request):
            await acquire_http_identity(request.scope,owner=self.owner,epoch=self.epoch)
            entered.set(); await asyncio.to_thread(release.wait); return {'ok':True}
        results = []
        thread = threading.Thread(target=lambda: results.append(self.client.get('/private')))
        thread.start(); self.addCleanup(lambda:(release.set(),thread.join(2)))
        self.assertTrue(entered.wait(3)); self.start()
        self.assertEqual(self.send().status_code,503)
        release.set(); thread.join(3); self.assertEqual(results[0].status_code,200)
        self.assertEqual(self.send().status_code,200)


if __name__ == '__main__': unittest.main()
