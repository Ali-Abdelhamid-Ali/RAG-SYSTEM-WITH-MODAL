"""Actual college clients against each real mounted ASGI factory, no network."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import os
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
from fastapi.testclient import TestClient
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.stores.access.retirement_raven_routes import MANIFEST_PATH, RECEIPT_PATH
import test_retirement_raven_export as fixture



class ASGIHTTP:
    def __init__(self, client): self.client=client
    def post(self, url, **kwargs):
        response=self.client.post(urlsplit(url).path, content=kwargs['data'], headers=kwargs['headers'])
        class Response:
            status_code=response.status_code
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def iter_content(self,chunk_size): yield response.content
        return Response()


class CrossServiceFactoryTest(unittest.TestCase):
    make_client=fixture.RavenExportTests.make_client
    def setUp(self):
        source=os.environ.get('EYE_COLLEGE_SOURCE')
        if not source or not Path(source,'eye_college').is_dir():
            self.skipTest('Set EYE_COLLEGE_SOURCE for cross-service contracts')
        path=patch.object(sys,'path',[str(Path(source)),*sys.path])
        path.start(); self.addCleanup(path.stop)
        stub=ModuleType('eye_college.account_deletion_revocation'); stub.DOCTYPE='Account Deletion Revocation Outbox'
        modules=patch.dict(sys.modules,{'frappe':ModuleType('frappe'),stub.__name__:stub})
        modules.start(); self.addCleanup(modules.stop)
        for name in list(sys.modules):
            if (name == 'eye_college' or name.startswith('eye_college.')) and name != stub.__name__:
                sys.modules.pop(name)
        signer=importlib.import_module('eye_college.account_deletion_admin_signer')
        self.AdminRevocationSigner, self.AdminSigningKey=signer.AdminRevocationSigner, signer.AdminSigningKey
        self.Endpoint=importlib.import_module('eye_college.account_deletion_admin_http').TrustedRevocationEndpoint
        self.Client=importlib.import_module('eye_college.account_deletion_raven_manifest_client').RavenManifestClient
        self.Delivery=importlib.import_module('eye_college.account_deletion_raven_ack_delivery').RavenRemovalDelivery
        fixture.RavenExportTests.setUp(self)
        RetirementRavenReceipt.__table__.create(self.engine)
        self.start=lambda: fixture.RavenExportTests.start(self)

    def test_college_clients_with_both_actual_factories(self):
        from test.scr.test_main import create_app
        from test.scr.integrations.test_raven_chat_app import _standalone_app
        with self.factory.begin() as session:
            for _ in range(2):
                ident=uuid4()
                session.add(RagChatJob(id=ident,job_key=ident.hex,kind='answer',owner_user_id=self.owner,
                    owner_identity_epoch=self.epoch,site='site',channel_id='dm',question_message_id=str(ident)))
        self.start()
        signer=self.AdminRevocationSigner(self.AdminSigningKey('admin','site',b'x'*32))
        with patch.dict(os.environ,{'RAVEN_INTEGRATION_MODE':'legacy_bridge',
                                    'LEGACY_BRIDGE_ROUTES_ENABLED':'false'},clear=False):
            for build in (create_app,_standalone_app):
                with self.subTest(factory=build.__name__):
                    app=build(); app.state.raven_chat_settings=SimpleNamespace(site='site')
                    app.state.retirement_erasure_ports = create_erasure_ports(); app.state.raven_chat_session_factory=self.factory; app.state.retirement_http_barrier=self.barrier
                    app.state.raven_service_auth_settings=self.app.state.raven_service_auth_settings
                    app.state.raven_service_auth_replay_store=fixture.Replay()
                    http=TestClient(app,base_url='https://testserver',raise_server_exceptions=True)
                    self.addCleanup(http.close)
                    transport=ASGIHTTP(http)
                    self.assertEqual(http.post(MANIFEST_PATH, content=b'{}').status_code, 401)
                    wrong_site=dict(site='wrong',owner_user_id=self.owner,identity_epoch=self.epoch,
                                    reference='operation-123',limit=1,cursor=None)
                    data=json.dumps(wrong_site,separators=(',',':')).encode()
                    headers=signer.sign_admin(site='site',url='https://testserver'+MANIFEST_PATH,body=data)
                    self.assertEqual(http.post(MANIFEST_PATH,content=data,headers=headers).status_code,400)
                    bad=dict(site='site',owner_user_id=self.owner,identity_epoch='b'*64,
                             reference='operation-123',limit=1,cursor=None)
                    data=json.dumps(bad,separators=(',',':')).encode()
                    headers=signer.sign_admin(site='site',url='https://testserver'+MANIFEST_PATH,body=data)
                    self.assertEqual(http.post(MANIFEST_PATH,content=data,headers=headers).status_code,409)
                    app.state.retirement_http_barrier=None
                    headers=signer.sign_admin(site='site',url='https://testserver'+MANIFEST_PATH,body=data)
                    self.assertEqual(http.post(MANIFEST_PATH,content=data,headers=headers).status_code,503)
                    app.state.retirement_http_barrier=self.barrier
                    endpoint=self.Endpoint('https://testserver'+MANIFEST_PATH,'site')
                    manifest=self.Client(endpoint=endpoint,signer=signer,http=transport,page_limit=1).fetch(
                        site='site',owner_user_id=self.owner,identity_epoch=self.epoch,reference='operation-123')
                    self.assertEqual(len(manifest.items),2)
                    invalid=dict(site='site',owner_user_id=self.owner,identity_epoch=self.epoch,
                                 reference='operation-123',scope='known_physical_or_unclassified_references_removed',
                                 manifest_digest='0'*64)
                    data=json.dumps(invalid,separators=(',',':')).encode()
                    headers=signer.sign_admin(site='site',url='https://testserver'+RECEIPT_PATH,body=data)
                    self.assertEqual(http.post(RECEIPT_PATH,content=data,headers=headers).status_code,409)
                    self.assertEqual(http.post(RECEIPT_PATH,content=data,headers=headers).status_code,401)
                    delivery=self.Delivery(endpoint=self.Endpoint('https://testserver'+RECEIPT_PATH,'site'),
                                                  signer=signer,http=transport)
                    event=dict(site='site',owner_user_id=self.owner,identity_epoch=self.epoch,event_reference='operation-123')
                    self.assertTrue(delivery.acknowledge(event,manifest.digest))
                    with self.factory() as session:
                        self.assertEqual(session.get(RetirementRavenReceipt,'operation-123').manifest_digest,manifest.digest)
