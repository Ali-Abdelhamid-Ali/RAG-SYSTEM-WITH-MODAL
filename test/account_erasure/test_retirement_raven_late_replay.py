"""Only identical signed attestations replay after the scoped SQL pass."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import json
from dataclasses import replace
import unittest
from types import SimpleNamespace
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.shared.service_auth import ServiceAuthRequest, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_raven_routes import RECEIPT_PATH, install_retirement_raven_routes
import test_retirement_raven_receipt as fixture


class LateRavenReplayTest(unittest.TestCase):
    def setUp(self):
        self.f=fixture.SignedRavenReceiptTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        app=FastAPI(); app.state.raven_chat_settings=SimpleNamespace(site='site')
        app.state.retirement_erasure_ports = create_erasure_ports(); app.state.raven_chat_session_factory=self.f.factory; app.state.retirement_http_barrier=self.f.barrier
        app.state.raven_service_auth_settings=self.f.client.app.state.raven_service_auth_settings
        app.state.raven_service_auth_replay_store=fixture.Replay()
        install_retirement_raven_routes(app)
        self.client=TestClient(app); self.addCleanup(self.client.close)
        self.raw=json.dumps(self.f.body,separators=(',',':')).encode()

    def send(self, data, nonce=None, key=None):
        req=ServiceAuthRequest('POST','http','testserver',RECEIPT_PATH,'',{},data)
        headers=sign_http_request(req,key=key or self.f.key,owner_user_id=None,channel_id=None,nonce=nonce or uuid4().hex)
        return self.client.post(RECEIPT_PATH,content=data,headers=headers)

    def test_post_sql_replay_requires_the_identical_attestation(self):
        nonce=uuid4().hex
        self.assertEqual(self.send(self.raw,nonce).status_code,200)
        self.assertEqual(self.f.run_signed_final()['jobs'],1)
        with self.f.factory() as session:
            self.assertIsNone(session.get(RagChatJob,self.f.mine))
            before=session.get(RetirementRavenReceipt,'operation-123').signed_ack
        self.assertEqual(self.send(self.raw,nonce).status_code,401)
        self.assertEqual(self.send(self.raw).status_code,200)
        second=ServiceKey('second-admin',ServicePurpose.ADMIN,'site',b'z'*32)
        settings=self.client.app.state.raven_service_auth_settings
        self.client.app.state.raven_service_auth_settings=replace(settings,keys=(*settings.keys,second))
        self.assertEqual(self.send(self.raw,key=second).status_code,200)
        with self.f.factory.begin() as session:
            subject=session.get(IdentityRetirementSubject,{'site':'site','owner_user_id':self.f.owner})
            subject.active_reference=None
        self.assertEqual(self.send(self.raw).status_code,409)
        with self.f.factory.begin() as session:
            subject=session.get(IdentityRetirementSubject,{'site':'site','owner_user_id':self.f.owner})
            subject.active_reference='operation-123'
        for field,value in (('owner_user_id','other@example.org'),('identity_epoch','b'*64),('manifest_digest','0'*64)):
            changed=json.dumps(dict(self.f.body,**{field:value}),separators=(',',':')).encode()
            self.assertEqual(self.send(changed).status_code,409)
        # Same JSON object with distinct bytes is not the original attestation.
        self.assertEqual(self.send(json.dumps(self.f.body,indent=1).encode()).status_code,409)
        with self.f.factory.begin() as session:
            row=session.get(RetirementRavenReceipt,'operation-123')
            self.assertEqual(row.signed_ack,before)
            session.delete(row)
        self.assertEqual(self.send(self.raw).status_code,409)
