"""Real signed Raven acknowledgement, scoped to the durable job manifest."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.integrations.retirement_erasure_composition import create_erasure_ports
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore
import json
from pathlib import Path
import sys
import unittest
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_digest import SCOPE, current_raven_manifest_digest
from scr.stores.access.retirement_raven_receiver import receive_raven_removal
from test_retirement_cache_receipt import Replay
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql


class SignedRavenReceiptTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        self.image_store = FileMobileImageStore(self.tmp.name, min_free_bytes=0, sweep_seconds=60)
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)
        self.mine = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=self.mine,job_key=self.mine.hex,kind='answer',owner_user_id=self.owner,
                owner_identity_epoch=self.epoch,site='site',channel_id='channel',question_message_id='question',
                raven_reply_message_id='reply'))
        stage_raven_job_manifest(self.factory,reference='operation-123',barrier_token=self.token, job_data=RetirementJobData())
        with self.factory() as session:
            digest = current_raven_manifest_digest(session,session.get(IdentityRetirementOperation,'operation-123'), job_data=RetirementJobData())
        self.body = dict(site='site', owner_user_id=self.owner, identity_epoch=self.epoch,
                         reference='operation-123',scope=SCOPE,manifest_digest=digest)
        self.key = ServiceKey('admin', ServicePurpose.ADMIN, 'site', b'x'*32)
        self.other = ServiceKey('jobs', ServicePurpose.JOBS, 'site', b'y'*32)
        self.site_key = ServiceKey('other', ServicePurpose.ADMIN, 'elsewhere', b'z'*32)
        app = FastAPI()
        app.state.raven_service_auth_settings = ServiceAuthSettings('signed','isolated','testserver',
            (self.key,self.other,self.site_key),'redis://localhost/0',allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store = Replay()
        @app.post('/raven-receipt')
        async def route(request: Request):
            return await receive_raven_removal(request,session_factory=self.factory,expected_site='site',job_data=RetirementJobData())
        self.client = TestClient(app)

    def send(self, body=None, *, key=None, nonce=None, tamper=None):
        data = json.dumps(body or self.body,separators=(',',':')).encode()
        request = ServiceAuthRequest('POST','http','testserver','/raven-receipt','',{},data)
        headers = sign_http_request(request,key=key or self.key,owner_user_id=None,channel_id=None,nonce=nonce or uuid4().hex)
        return self.client.post('/raven-receipt',content=tamper or data,headers=headers)

    def run_signed_final(self):
        self.ensure_synthetic_trace_receipt()
        return finalize_retirement_sql(self.factory, ports=create_erasure_ports(),reference='operation-123',barrier_token=self.token,
            semantic_root=self.tmp.name, image_store=self.image_store, image_root=self.tmp.name)

    def test_scope_binding_signature_and_idempotency(self):
        self.assertEqual(self.send(key=self.other).status_code,401)
        self.assertEqual(self.send(key=self.site_key).status_code,401)
        self.assertEqual(self.send(tamper=b'{}').status_code,401)
        self.assertEqual(self.send(dict(self.body,manifest_digest='0'*64)).status_code,409)
        self.assertEqual(self.send(dict(self.body,owner_user_id='other@example.org')).status_code,409)
        self.assertEqual(self.send(dict(self.body,identity_epoch='b'*64)).status_code,409)
        self.assertEqual(self.send(dict(self.body,reference='other-ref')).status_code,409)
        self.assertEqual(self.send(dict(self.body,scope='everything')).status_code,400)
        with self.factory() as session: self.assertIsNone(session.get(RetirementRavenReceipt,'operation-123'))
        nonce = uuid4().hex
        self.assertEqual(self.send(nonce=nonce).status_code,200)
        self.assertEqual(self.send(nonce=nonce).status_code,401)
        self.assertEqual(self.send().status_code,200)
        with self.factory() as session:
            self.assertEqual(session.get(RetirementRavenReceipt,'operation-123').manifest_digest,self.body['manifest_digest'])

    def test_sql_waits_then_passes_only_after_signed_ack(self):
        with self.assertRaisesRegex(RetirementOperationConflict,'Raven'): self.run_signed_final()
        with self.factory() as session: self.assertIsNotNone(session.get(RagChatJob,self.mine))
        self.assertEqual(self.send().status_code,200)
        result = self.run_signed_final()
        self.assertEqual(result['jobs'],1)
        with self.factory() as session: self.assertIsNone(session.get(RagChatJob,self.mine))

    def test_malformed_existing_receipt_never_produces_success(self):
        with self.factory.begin() as session:
            session.add(RetirementRavenReceipt(reference='operation-123',manifest_digest=self.body['manifest_digest'],
                                                signed_ack='{}'))
        self.assertEqual(self.send().status_code,409)
        with self.assertRaises(RetirementOperationConflict): self.run_signed_final()
        with self.factory() as session: self.assertIsNotNone(session.get(RagChatJob,self.mine))

    def test_changed_manifest_invalidates_prior_signed_ack(self):
        self.assertEqual(self.send().status_code,200)
        with self.factory.begin() as session:
            session.get(RagChatJob,self.mine).raven_reply_message_id = 'changed'
        with self.assertRaises(RetirementOperationConflict): self.run_signed_final()
        with self.factory() as session: self.assertIsNotNone(session.get(RagChatJob,self.mine))


if __name__ == '__main__': unittest.main()
