"""Actual export ASGI/signature/SQL path consumed by Frappe's bounded client.

Synthetic key and local SQLite only; minimal Frappe import stub, no ORM/deletion.
"""
from pathlib import Path
import os
import sys
import types
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import test_retirement_raven_export as fixture_module
from scr.DB.models.rag_chat_job import RagChatJob

_source = os.environ.get('EYE_COLLEGE_SOURCE')
if not _source:
    raise unittest.SkipTest('Set EYE_COLLEGE_SOURCE for the cross-service contract test')
_FRAPPE = Path(_source)
sys.path.insert(0, str(_FRAPPE))
_stub = types.ModuleType('eye_college.account_deletion_revocation')
_stub.DOCTYPE = 'Account Deletion Revocation Outbox'
with patch.dict(sys.modules, {'frappe': types.ModuleType('frappe'),
                             'eye_college.account_deletion_revocation': _stub}):
    from eye_college.account_deletion_admin_signer import AdminRevocationSigner, AdminSigningKey
    from eye_college.account_deletion_revocation_delivery import TrustedRevocationEndpoint
    from eye_college.account_deletion_raven_manifest_client import RavenManifestClient, ManifestIncomplete


class CrossServiceManifestTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.RavenExportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.http = TestClient(self.fixture.app, base_url='https://testserver')
        self.addCleanup(self.http.close)
        self.calls = 0

    def client(self, *, alter_owner=False):
        outer = self
        class Http:
            def post(self, url, **kwargs):
                outer.assertTrue(kwargs['verify'])
                outer.assertFalse(kwargs['allow_redirects'])
                outer.calls += 1
                response = outer.http.post(url, content=kwargs['data'], headers=kwargs['headers'])
                class Response:
                    status_code = response.status_code
                    def __enter__(self): return self
                    def __exit__(self, *_): pass
                    def iter_content(self, chunk_size): yield response.content
                return Response()
        return RavenManifestClient(endpoint=TrustedRevocationEndpoint('https://testserver/manifest','site'),
            signer=AdminRevocationSigner(AdminSigningKey('admin','site',b'x'*32)), http=Http(), page_limit=1)

    def test_actual_two_page_export_with_real_frappe_signer(self):
        f = self.fixture
        with f.factory.begin() as session:
            for index in range(2):
                ident = uuid4()
                session.add(RagChatJob(id=ident,job_key=ident.hex,kind='answer',owner_user_id=f.owner,
                    owner_identity_epoch=f.epoch,site='site',channel_id='dm',question_message_id=f'q{index}'))
        f.start()
        result = self.client().fetch(site='site', owner_user_id=f.owner, identity_epoch=f.epoch,
                                     reference='operation-123')
        self.assertEqual(self.calls, 2)
        self.assertEqual({item['question_message_id'] for item in result.items}, {'q0','q1'})
        self.assertTrue(all(item['source_kind']=='unclassified' for item in result.items))

    def test_signed_but_wrong_account_never_returns_manifest(self):
        f = self.fixture
        f.start()
        with self.assertRaises(ManifestIncomplete):
            self.client().fetch(site='site', owner_user_id='other@example.org', identity_epoch=f.epoch,
                                reference='operation-123')
        self.assertEqual(self.calls, 1)
