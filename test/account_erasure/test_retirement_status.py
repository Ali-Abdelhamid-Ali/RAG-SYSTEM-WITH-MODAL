"""Signed status discloses only operation progress, never subject details."""
import json
import unittest
from types import SimpleNamespace
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from scr.stores.access.retirement_status import STATUS_PATH, install_retirement_status_route
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import retirement_sql_fixture as fixture
import test_retirement_cache_receipt as auth_fixture


class StatusTests(unittest.TestCase):
    setUp = fixture.SQLFinalizerFixture.setUp

    def test_signed_bound_status_and_refusals(self):
        from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
        RetirementRavenReceipt.__table__.create(self.engine)
        app=FastAPI(); app.state.raven_chat_settings=SimpleNamespace(site='site')
        app.state.raven_chat_session_factory=self.factory
        app.state.retirement_erasure_ports=create_erasure_ports()
        key=ServiceKey('admin',ServicePurpose.ADMIN,'site',b'x'*32)
        app.state.raven_service_auth_settings=ServiceAuthSettings('signed','isolated','testserver',(key,),
            'redis://localhost/0',allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store=auth_fixture.Replay()
        install_retirement_status_route(app)
        client=TestClient(app); self.addCleanup(client.close)
        body=dict(site='site',owner_user_id=self.owner,identity_epoch=self.epoch,reference='operation-123')
        def send(value):
            data=json.dumps(value,separators=(',',':')).encode()
            req=ServiceAuthRequest('POST','http','testserver',STATUS_PATH,'',{},data)
            headers=sign_http_request(req,key=key,owner_user_id=None,channel_id=None,nonce=uuid4().hex)
            return client.post(STATUS_PATH,content=data,headers=headers)
        self.assertEqual(client.post(STATUS_PATH,json=body).status_code,401)
        response=send(body); self.assertEqual(response.status_code,200)
        self.assertTrue(response.json()['revocation_recorded'])
        self.assertFalse(response.json()['account_deletion_complete'])
        self.assertEqual(response.json()['historical_storage_scope'], 'unassessed')
        self.assertIsNone(response.json()['known_mobile_job_images'])
        self.assertNotIn(self.owner,response.text); self.assertNotIn(self.epoch,response.text)
        self.assertEqual(send(dict(body,identity_epoch='b'*64)).status_code,409)
        self.assertEqual(send(dict(body,site='wrong')).status_code,400)
        app.state.raven_chat_session_factory=None
        self.assertEqual(send(body).status_code,503)
