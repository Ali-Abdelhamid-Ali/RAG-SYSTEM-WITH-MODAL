"""Committed worker callbacks through mounted RAG APIs and disposable bytes.

SQLite and in-memory Frappe stand-ins only; no MariaDB or Frappe site acceptance.
"""
import os
import importlib
from pathlib import Path
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from fastapi.testclient import TestClient
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.stores.access.retirement_revocation_route import REVOCATION_PATH
from scr.stores.access.retirement_raven_routes import MANIFEST_PATH, RECEIPT_PATH


class RealWorkerPipelineTest(unittest.TestCase):
    def setUp(self):
        college=os.environ.get('EYE_COLLEGE_SOURCE'); frappe_source=os.environ.get('FRAPPE_TEST_SOURCE')
        if not college or not frappe_source or not Path(college,'eye_college').is_dir() or not Path(frappe_source,'frappe').is_dir():
            self.skipTest('Set EYE_COLLEGE_SOURCE and FRAPPE_TEST_SOURCE for the Frappe worker test')
        path=patch.object(sys,'path',[college,frappe_source,*sys.path]); path.start(); self.addCleanup(path.stop)
        def targeted(name):
            return name == 'frappe' or name.startswith('frappe.') or name == 'eye_college' or name.startswith('eye_college.') or name.startswith('raven_worker_')
        prior={name:module for name,module in sys.modules.items() if targeted(name)}
        def restore():
            for name in list(sys.modules):
                if targeted(name): sys.modules.pop(name)
            sys.modules.update(prior)
        self.addCleanup(restore)
        for name in prior: sys.modules.pop(name)
        global frappe, jobs, revoke, fetch, apply, intents, file_worker, final, ack
        global RevocationDelivery, TrustedRevocationEndpoint, RavenManifestClient
        frappe=importlib.import_module('frappe')
        def module(name): return importlib.import_module('eye_college.account_deletion_'+name)
        jobs, revoke = module('revocation_jobs'), module('revocation_worker')
        fetch, apply = module('raven_fetch_job'), module('raven_apply_job')
        intents, file_worker = module('raven_file_intents'), module('raven_file_worker')
        final, ack = module('raven_file_final_worker'), module('raven_ack_worker')
        delivery_module=module('revocation_delivery')
        RevocationDelivery, TrustedRevocationEndpoint=delivery_module.RevocationDelivery, delivery_module.TrustedRevocationEndpoint
        RavenManifestClient=module('raven_manifest_client').RavenManifestClient
        file_fixture=importlib.import_module('raven_worker_file_fixture')
        file_fixture.CycleFixture.setup_cycle(self)
        local_fixture=importlib.import_module('raven_worker_local_fixture')
        self.local_job=local_fixture.setup_local_preparation(self)
        importlib.import_module('raven_worker_inbox_fixture').setup_local_inbox(self)
        self.photo_completion=module('photo_completion')
        LocalHTTP=importlib.import_module('raven_worker_connected_fixture').LocalHTTP
        from test.scr.integrations.test_raven_chat_app import _standalone_app
        with patch.dict(os.environ,{'RAVEN_INTEGRATION_MODE':'legacy_bridge'},clear=False): app=_standalone_app()
        app.state.raven_chat_settings=SimpleNamespace(site='site')
        app.state.raven_chat_session_factory=self.factory
        app.state.retirement_http_barrier=self.barrier
        from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
        from test_retirement_cache_receipt import Replay
        key=ServiceKey('admin',ServicePurpose.ADMIN,'site',b'x'*32)
        app.state.raven_service_auth_settings=ServiceAuthSettings('signed','isolated','testserver',
            (key,),'redis://localhost/0',allow_insecure_same_host_http=True)
        app.state.raven_service_auth_replay_store=Replay()
        self.http=TestClient(app,base_url='https://testserver'); self.addCleanup(self.http.close)
        self.transport=LocalHTTP(self.http)
        endpoint=lambda path: TrustedRevocationEndpoint('https://testserver'+path,'site')
        delivery=RevocationDelivery(endpoint=endpoint(REVOCATION_PATH),signer=self.signer,http=self.transport)
        client=RavenManifestClient(endpoint=endpoint(MANIFEST_PATH),signer=self.signer,http=self.transport)
        patches=[patch.object(jobs,'_delivery',return_value=delivery),
                 patch.object(fetch,'configured_manifest_client',return_value=(client,'assistant')),
                 patch.object(jobs,'configured_admin_components',return_value=(endpoint(RECEIPT_PATH),self.signer)),
                 patch('eye_college.account_deletion_admin_http.requests.Session',return_value=self.transport),
                 patch.object(revoke,'now_datetime',return_value=datetime(2026,2,1))]
        for item in patches: item.start(); self.addCleanup(item.stop)

    def commit_jobs(self):
        self.queued.extend(self.pending); self.pending.clear()

    def run_next(self, expected):
        self.assertTrue(self.queued)
        path,kwargs=self.queued.pop(0)
        self.assertEqual(path,expected)
        self.assertTrue(kwargs.pop('enqueue_after_commit'))
        table={jobs._JOB:jobs.deliver_job,fetch.WORKER:apply.apply_manifest_job,
               'eye_college.account_deletion_raven_fetch_job.fetch_manifest_job':fetch.fetch_manifest_job,
               'eye_college.account_deletion_raven_file_intents.stage_raven_file_intents_job':intents.stage_raven_file_intents_job,
               intents.WORKER:file_worker.run_raven_file_intent_job,
               'eye_college.account_deletion_raven_file_final_worker.finalize_raven_files_job':final.finalize_raven_files_job,
               apply.ACK_WORKER:ack.acknowledge_job,
               'eye_college.account_deletion_local_preparation.prepare_local_identity_job':self.local_job.prepare_local_identity_job,
               self.photo_completion.WORKER:self.photo_completion.complete_photo_preparation_job}
        return table[path](**kwargs)

    def test_remote_commit_survives_lost_local_receipt_and_retry(self):
        original=frappe.get_doc
        def failing_doc(doctype,*args,**kwargs):
            if isinstance(doctype,dict) and doctype.get('doctype') == fetch.ACK:
                raise RuntimeError('synthetic local write failure')
            return original(doctype,*args,**kwargs)
        with patch.object(frappe,'get_doc',side_effect=failing_doc):
            with self.assertRaisesRegex(RuntimeError,'synthetic local write failure'):
                jobs.deliver_job(self.reference)
        self.assertNotIn((fetch.ACK,self.reference),self.db.rows)
        self.assertEqual(self.pending,[])
        with self.factory() as session:
            receipt=session.get(RetirementCacheDrain,self.reference)
            self.assertIsNotNone(receipt); stamp=receipt.revoked_at
        self.assertEqual(jobs.deliver_job(self.reference),self.reference)
        with self.factory() as session:
            self.assertEqual(session.get(RetirementCacheDrain,self.reference).revoked_at,stamp)
        self.assertEqual(len(self.pending),1)
        self.assertEqual(self.queued,[])

    def test_commit_callbacks_reach_signed_removal_ack(self):
        self.assertEqual(jobs.deliver_job(self.reference),self.reference)
        self.assertIn((fetch.ACK,self.reference),self.db.rows)
        self.assertEqual(self.queued,[]); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_fetch_job.fetch_manifest_job'); self.commit_jobs()
        self.assertEqual(self.run_next(fetch.WORKER),'files_pending'); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_file_intents.stage_raven_file_intents_job'); self.commit_jobs()
        self.run_next(intents.WORKER); self.commit_jobs()
        self.assertEqual(self.run_next(fetch.WORKER),'file_paths_pending'); self.commit_jobs()
        self.run_next('eye_college.account_deletion_raven_file_final_worker.finalize_raven_files_job'); self.commit_jobs()
        self.assertFalse(self.path.exists())
        self.assertNotIn(('Raven Message','q'),self.db.rows)
        self.assertIn((apply.COMPLETION,self.reference),self.db.rows)
        self.run_next(apply.ACK_WORKER); self.commit_jobs()
        self.assertIn((ack.ACK,self.reference),self.db.rows)
        with self.factory() as session:
            receipt=session.get(RetirementRavenReceipt,self.reference)
            self.assertIsNotNone(receipt)
        self.assertEqual(self.run_next('eye_college.account_deletion_local_preparation.prepare_local_identity_job'), 'local_prepared')
        self.commit_jobs()
        self.assertIn(('Account Deletion Local Preparation',self.reference),self.db.rows)
        self.assertEqual(self.db.rows['User',self.owner]['full_name'], 'Retired')
        self.assertEqual(self.run_next(self.photo_completion.WORKER), 'photos_completed')
        self.commit_jobs()
        self.assertIn(('Account Deletion Photo Completion',self.reference),self.db.rows)
        self.assertEqual(self.queued,[])
