"""The mounted Raven exchange refuses bad scope, auth and unavailable state."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import json
import unittest
from types import SimpleNamespace
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.shared.service_auth import ServiceAuthRequest, sign_http_request
from scr.stores.access.retirement_raven_routes import MANIFEST_PATH, RECEIPT_PATH, install_retirement_raven_routes
from scr.stores.access.retirement_raven_digest import SCOPE
import test_retirement_raven_export as fixture


class MountedRavenRoutesTest(unittest.TestCase):
    make_client = fixture.RavenExportTests.make_client

    def setUp(self):
        fixture.RavenExportTests.setUp(self)
        RetirementRavenReceipt.__table__.create(self.engine)
        self.start = lambda: fixture.RavenExportTests.start(self)
        app=FastAPI(); app.state.raven_chat_settings=SimpleNamespace(site='site')
        app.state.retirement_erasure_ports = create_erasure_ports(); app.state.raven_chat_session_factory=self.factory; app.state.retirement_http_barrier=self.barrier
        app.state.raven_service_auth_settings=self.app.state.raven_service_auth_settings
        app.state.raven_service_auth_replay_store=self.app.state.raven_service_auth_replay_store
        install_retirement_raven_routes(app)
        self.client=TestClient(app); self.addCleanup(self.client.close)

    def send(self, path, body, *, key=None, nonce=None, tamper=None):
        data=json.dumps(body,separators=(',',':')).encode()
        req=ServiceAuthRequest('POST','http','testserver',path,'',{},data)
        headers=sign_http_request(req,key=key or self.key,owner_user_id=None,channel_id=None,nonce=nonce or uuid4().hex)
        return self.client.post(path,content=data if tamper is None else tamper,headers=headers)

    def test_auth_scope_digest_and_replay(self):
        self.start()
        class ForbiddenFactory:
            def __call__(self): raise AssertionError('SQL touched')
            def begin(self): raise AssertionError('SQL touched')
        original=self.client.app.state.raven_chat_session_factory
        self.client.app.state.raven_chat_session_factory=ForbiddenFactory()
        for path,body in ((MANIFEST_PATH,self.body),(RECEIPT_PATH,dict(self.body,scope=SCOPE,manifest_digest='0'*64))):
            with self.subTest(path=path):
                self.assertEqual(self.send(path,body,key=self.other).status_code,401)
                self.assertEqual(self.send(path,body,tamper=b'{}').status_code,401)
        self.client.app.state.raven_chat_session_factory=original
        self.assertEqual(self.send(MANIFEST_PATH,dict(self.body,site='wrong')).status_code,400)
        self.assertEqual(self.send(MANIFEST_PATH,dict(self.body,identity_epoch='b'*64)).status_code,409)
        nonce=uuid4().hex; first=self.send(MANIFEST_PATH,self.body,nonce=nonce)
        self.assertEqual(first.status_code,200); self.assertEqual(self.send(MANIFEST_PATH,self.body,nonce=nonce).status_code,401)
        receipt={k:self.body[k] for k in ('site','owner_user_id','identity_epoch','reference')}
        receipt.update(scope=SCOPE,manifest_digest='0'*64)
        self.assertEqual(self.send(RECEIPT_PATH,receipt).status_code,409)
        receipt['manifest_digest']=first.json()['manifest_digest']
        self.assertEqual(self.send(RECEIPT_PATH,dict(receipt,identity_epoch='b'*64)).status_code,409)
        self.assertEqual(self.send(RECEIPT_PATH,receipt).status_code,200)
        with self.factory() as session:
            self.assertIsNotNone(session.get(RetirementRavenReceipt,'operation-123'))

    def test_missing_barrier_runtime_and_schema_are_fixed_503(self):
        app=self.client.app
        for path, body in ((MANIFEST_PATH,self.body),(RECEIPT_PATH,dict(self.body))):
            app.state.retirement_http_barrier=None
            result=self.send(path,body)
            self.assertEqual(result.status_code,503); self.assertNotIn(self.owner,result.text)
            app.state.retirement_http_barrier=self.barrier
            app.state.raven_chat_session_factory=None
            self.assertEqual(self.send(path,body).status_code,503)
            app.state.raven_chat_session_factory=self.factory
        engine=create_engine('sqlite:///'+self.tmp.name+'/empty'); self.addCleanup(engine.dispose)
        app.state.raven_chat_session_factory=sessionmaker(engine)
        result=self.send(MANIFEST_PATH,self.body)
        self.assertEqual(result.status_code,503); self.assertNotIn(self.owner,result.text)
        receipt={k:self.body[k] for k in ('site','owner_user_id','identity_epoch','reference')}
        receipt.update(scope=SCOPE,manifest_digest='0'*64)
        result=self.send(RECEIPT_PATH,receipt)
        self.assertEqual(result.status_code,503); self.assertNotIn(self.owner,result.text)
