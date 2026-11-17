"""Known-reference progress never claims historical Raven completeness."""
from scr.DB.crud.retirement_job_data import RetirementJobData
import unittest
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_digest
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_progress import advance_known_raven_references
import test_retirement_raven_receipt as fixture


class RavenProgressTests(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.SignedRavenReceiptTests(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.args=dict(reference='operation-123',barrier_token=self.fixture.token)

    def progress(self):
        return advance_known_raven_references(self.fixture.factory,**self.args, job_data=RetirementJobData())

    def test_waits_for_verified_removal_then_only_claims_known_scope(self):
        self.assertEqual(self.progress(),'raven_ack_pending')
        self.assertEqual(self.fixture.send().status_code,200)
        self.assertEqual(self.progress(),'known_raven_references_removed')
        with self.fixture.factory.begin() as session:
            session.get(RagChatJob,self.fixture.mine).raven_reply_message_id='changed'
        with self.assertRaises(RetirementOperationConflict): self.progress()

    def test_empty_manifest_still_requires_signed_college_ack_before_sql(self):
        with self.fixture.factory.begin() as session:
            for row in session.query(RetirementRavenManifest).all():
                session.delete(row)
            session.delete(session.get(RagChatJob, self.fixture.mine))
        with self.fixture.factory() as session:
            self.fixture.body['manifest_digest'] = current_raven_manifest_digest(
                session, session.get(IdentityRetirementOperation, 'operation-123'), job_data=RetirementJobData())
        self.assertEqual(self.progress(), 'raven_ack_pending')
        with self.assertRaisesRegex(RetirementOperationConflict, 'Raven'):
            self.fixture.run_signed_final()
        self.assertEqual(self.fixture.send().status_code, 200)
        self.assertEqual(self.progress(), 'known_raven_references_removed')
        self.assertEqual(self.fixture.run_signed_final()['jobs'], 0)

    def test_disappeared_job_does_not_look_like_empty_manifest(self):
        with self.fixture.factory.begin() as session:
            session.delete(session.get(RagChatJob,self.fixture.mine))
        # Existing manifest for the deleted job is a conflict, never treated as empty.
        with self.assertRaises(RetirementOperationConflict): self.progress()
