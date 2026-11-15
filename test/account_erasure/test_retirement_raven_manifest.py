"""SQLite tests for conservative Raven reference capture; no Frappe deletes."""
from scr.DB.crud.retirement_job_data import RetirementJobData
import unittest
from uuid import uuid4
from retirement_sql_trace_fixture import SyntheticSQLFinalizerFixture as SQLFinalizerFixture
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_operation import RetirementOperationConflict


class ManifestTests(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        RetirementRavenManifest.__table__.create(self.engine)
        RetirementRavenReceipt.__table__.create(self.engine)
    def capture(self):
        return stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData())
    def job(self, owner, epoch, site='site'):
        ident = uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=ident, job_key=ident.hex, kind='answer', owner_user_id=owner,
                owner_identity_epoch=epoch, site=site, channel_id='channel', question_message_id='question',
                raven_reply_message_id='reply'))
        return ident
    def test_capture_replay_and_scope(self):
        mine = self.job(self.owner, self.epoch)
        self.job('other@example.invalid', self.epoch)
        self.job(self.owner, 'b'*64)
        self.job(self.owner, self.epoch, 'other-site')
        self.assertEqual(self.capture(), 1)
        self.assertEqual(self.capture(), 1)
        with self.factory() as session:
            rows = session.query(RetirementRavenManifest).all()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual((row.job_id, row.question_message_id, row.raven_reply_message_id, row.source_kind),
                             (str(mine), 'question', 'reply', 'unclassified'))
            self.assertEqual(session.query(RetirementRavenReceipt).count(), 0)
    def test_changed_binding_rejected_without_overwrite(self):
        mine = self.job(self.owner, self.epoch)
        self.capture()
        with self.factory.begin() as session:
            session.get(RagChatJob, mine).raven_reply_message_id = 'different'
        with self.assertRaises(RetirementOperationConflict): self.capture()
        with self.factory() as session:
            self.assertEqual(session.get(RetirementRavenManifest, ('operation-123', str(mine))).raven_reply_message_id, 'reply')
    def test_empty_jobs_never_creates_receipt(self):
        self.assertEqual(self.capture(), 0)
        with self.factory() as session:
            self.assertEqual(session.query(RetirementRavenReceipt).count(), 0)
    def test_requires_barrier(self):
        with self.assertRaises(RetirementOperationConflict):
            stage_raven_job_manifest(self.factory, reference='operation-123', barrier_token=None, job_data=RetirementJobData())
