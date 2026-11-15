"""Synthetic cross-component test; no MariaDB, filesystem deletion, or network."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from retirement_sql_fixture import SQLFinalizerFixture
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from eye_college.account_deletion_revocation import _event_reference
from eye_college.account_deletion_admin_signer import AdminSigningKey, AdminRevocationSigner
from eye_college import account_deletion_raven_dm as dm
from eye_college import account_deletion_raven_fetch_job as fetch, account_deletion_raven_apply_job as apply
from eye_college.tests.test_account_deletion_raven_delete_pure import DB, Row

class Response:
    def __init__(self, response): self.response, self.status_code = response, response.status_code
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def iter_content(self, chunk_size): yield self.response.content

class LocalHTTP:
    def __init__(self, client): self.client = client
    def post(self, url, **kwargs):
        return Response(self.client.post(url, content=kwargs['data'], headers=kwargs['headers']))

class ConnectedRavenFixture:
    def setUp(self):
        SQLFinalizerFixture.setUp(self)
        self.token.close()
        self.reference = _event_reference('req')
        with self.factory.begin() as session:
            session.delete(session.get(RetirementCacheDrain,'operation-123'))
            session.delete(session.get(IdentityRetirementOperation,'operation-123'))
            session.get(IdentityRetirementSubject,('site',self.owner)).active_reference=None
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)
        self.job = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=self.job, job_key=self.job.hex, kind='answer', site='site',
                owner_user_id=self.owner, owner_identity_epoch=self.epoch, channel_id='dm',
                question_message_id='q', raven_reply_message_id='a'))
        self.signer = AdminRevocationSigner(AdminSigningKey('admin','site',b'x'*32))
        self.db, self.deleted, self.pending, self.queued = DB(), [], [], []
        self.db.transaction_writes = 0
        event = Row(event_reference=self.reference,request_reference='req',site='site',
                    owner_user_id=self.owner,identity_epoch=self.epoch,state='oauth_revoked')
        self.db.rows[fetch.DOCTYPE,self.reference] = event
        self.db.rows.pop(('Account Deletion Revocation Outbox','retire-test'))
        self.db.rows['Raven Channel','dm']['dm_user_1'] = self.owner
        for name, author in [('q',self.owner),('a','assistant')]:
            self.db.rows['Raven Message',name] = Row(name=name,channel_id='dm',owner=author,
                message_type='Text',is_thread=0,creation=datetime(2026,2,1))
        def doc(doctype, name=None, **kwargs):
            if isinstance(doctype, dict):
                class Receipt:
                    def insert(inner, **kw): self.db.rows[(doctype['doctype'],doctype.get('step_reference',doctype.get('event_reference')))] = Row(doctype)
                return Receipt()
            class Message:
                def delete(inner, **kw): self.deleted.append(name); self.db.rows.pop((doctype,name))
            return Message()
        def enqueue(method, **kwargs):
            assert kwargs['enqueue_after_commit']
            self.pending.append((method,kwargs))
        for p in [patch.object(dm.frappe,'db',self.db,create=True),patch.object(dm.frappe,'get_doc',doc),
                  patch.object(dm.frappe,'local',SimpleNamespace(job=True),create=True),
                  patch.object(dm.frappe,'enqueue',enqueue),
                  patch.object(fetch,'prepare_due_revocation',return_value=self.reference),
                  patch.object(apply,'prepare_due_revocation',return_value=self.reference),
                  patch.object(apply,'require_raven_locking_session',lambda: None),
                  patch.object(apply,'lock_channel_members',lambda _: [Row(user_id=self.owner),Row(user_id='assistant')]),
                  patch.object(dm,'prepare_due_revocation',return_value=self.reference),
                  patch.object(dm,'require_raven_locking_session',lambda: None),
                  patch.object(dm,'lock_channel_members',lambda _: [Row(user_id=self.owner),Row(user_id='assistant')])]:
            p.start(); self.addCleanup(p.stop)
