"""Drive the existing coordinator through a scoped SQL pass, not account completion."""
from scr.integrations.retirement_erasure_composition import create_erasure_ports
import unittest
from sqlalchemy import delete
from unittest.mock import patch
from uuid import uuid4
from pathlib import Path
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_coordinator import _run_cycle
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_dispatch import run_retirement_page
import test_retirement_raven_receipt as receipt_fixture
import test_retirement_checkpoint_sweep as checkpoint_fixture


class SQLCycleTests(unittest.TestCase):
    def setUp(self):
        self.f=receipt_fixture.SignedRavenReceiptTests(); self.f.setUp(); self.addCleanup(self.f.doCleanups)
        self.args=dict(ports=create_erasure_ports(), reference='operation-123',original_store=None,image_store=self.f.image_store,image_root=self.f.tmp.name,
                       semantic_root=self.f.tmp.name,retry_failed=False,checkpoint_store=checkpoint_fixture._Store(),
                       barrier_token=self.f.token, trace_service=self.f.synthetic_trace)

    def run_cycle(self): return _run_cycle(self.f.factory,**self.args)

    def test_ack_gates_sql_then_replay_preserves_fence_and_other_data(self):
        other_job=uuid4(); academic=uuid4()
        with self.f.factory.begin() as session:
            session.add(RagChatJob(id=other_job,job_key=other_job.hex,kind='answer',owner_user_id='other@example.invalid',
                owner_identity_epoch='b'*64,site='site',channel_id='other',question_message_id='other'))
            session.add(RagLibraryResource(id=academic,scope='public',owner_user_id=None,course_ref='course',
                title='public',publication_state='published',created_by_user_id='faculty@example.invalid'))
        self.assertEqual(self.run_cycle().state,'raven_ack_pending')
        with self.f.factory() as session: self.assertIsNotNone(session.get(RagChatJob,self.f.mine))
        self.assertEqual(self.f.send().status_code,200)
        self.assertEqual(self.run_cycle().state,'sql_pass_completed')
        with self.f.factory() as session:
            self.assertIsNone(session.get(RagChatJob,self.f.mine))
            self.assertIsNotNone(session.get(RagChatJob,other_job))
            self.assertIsNotNone(session.get(RagLibraryResource,academic))
            self.assertIsNotNone(session.get(RetirementSQLReceipt,'operation-123'))
            self.assertEqual(session.get(IdentityRetirementSubject,('site',self.f.owner)).active_reference,'operation-123')
            self.assertEqual(session.get(IdentityRetirementOperation,'operation-123').state,'sql_pass_completed')
        with patch('scr.stores.access.retirement_cycle_library.stage_retirement_library_cleanup',side_effect=AssertionError('restaged')):
            self.assertEqual(self.run_cycle().state,'sql_pass_completed')
        with self.f.factory.begin() as session:
            session.execute(delete(RetirementSQLReceipt).where(RetirementSQLReceipt.reference=='operation-123'))
        with self.assertRaises(RetirementOperationConflict): self.run_cycle()

    def test_dispatch_runs_real_batch_through_scoped_sql(self):
        self.f.token.close()
        args={key:value for key,value in self.args.items() if key not in ('reference','barrier_token')}
        args.update(worker_barrier=self.f.barrier,hybrid_qdrant=None)
        first=run_retirement_page(self.f.factory,worker_arguments=args)
        self.assertEqual((first.processed,first.pending,first.failed),(1,1,0))
        self.assertEqual(self.f.send().status_code,200)
        second=run_retirement_page(self.f.factory,worker_arguments=args)
        self.assertEqual((second.processed,second.pending,second.failed),(1,1,0))
        with self.f.factory() as session:
            self.assertEqual(session.get(IdentityRetirementOperation,'operation-123').state,'sql_pass_completed')
            self.assertIsNotNone(session.get(RetirementSQLReceipt,'operation-123'))
        self.assertEqual(run_retirement_page(self.f.factory,worker_arguments=args).processed,0)

    def test_other_epoch_private_rows_and_bytes_survive_scoped_sql(self):
        other_job, resource, version, retrieval, feedback = (uuid4() for _ in range(5))
        path=Path(self.f.tmp.name)/'other-epoch.bin'; path.write_bytes(b'other-epoch-private')
        with self.f.factory.begin() as session:
            session.add(RagChatJob(id=other_job,job_key=other_job.hex,kind='answer',owner_user_id=self.f.owner,
                owner_identity_epoch='b'*64,site='site',channel_id='other-channel',question_message_id='other-q',
                raven_reply_message_id='other-answer',source_revision=1))
            session.add(MobileAssistantTurn(job_id=other_job,owner_user_id=self.f.owner,site='site',
                channel_id='other-channel',request_id=str(uuid4()),course='course',mode='quick',question_digest='a'*64))
            session.add(RetrievalResult(id=retrieval,raven_owner_user_id=self.f.owner,raven_site='site',
                raven_channel_id='other-channel',raven_query_message_id='other-q',raven_source_revision=1,
                raven_provenance_key=uuid4().hex,retrieval_request_id=uuid4(),provider='test',
                collection_name='test',chunk_id='chunk',selected_rank=1))
            session.add(MessageFeedback(id=feedback,raven_owner_user_id=self.f.owner,raven_site='site',
                raven_channel_id='other-channel',raven_message_id='other-answer',raven_provenance_key=uuid4().hex))
            session.add(RagLibraryResource(id=resource,scope='private',owner_user_id=self.f.owner,
                owner_identity_epoch='b'*64,course_ref='course',title='other epoch',publication_state='private',
                created_by_user_id=self.f.owner))
            session.add(RagLibraryVersion(id=version,resource_id=resource,version_number=1,state='staged',
                original_retention='private',original_relative_path='other-epoch.bin',index_profile='hybrid-v1',
                created_by_user_id=self.f.owner))
        self.assertEqual(self.f.send().status_code,200)
        self.assertEqual(self.run_cycle().state,'sql_pass_completed')
        with self.f.factory() as session:
            for model,ident in ((RagChatJob,other_job),(MobileAssistantTurn,other_job),(RetrievalResult,retrieval),
                                (MessageFeedback,feedback),(RagLibraryResource,resource),(RagLibraryVersion,version)):
                self.assertIsNotNone(session.get(model,ident))
            self.assertIsNone(session.get(RagChatJob,self.f.mine))
        self.assertEqual(path.read_bytes(),b'other-epoch-private')

    def test_legacy_job_after_existing_manifest_is_not_reinterpreted(self):
        legacy=uuid4()
        with self.f.factory.begin() as session:
            session.add(RagChatJob(id=legacy,job_key=legacy.hex,kind='answer',owner_user_id=self.f.owner,
                owner_identity_epoch=None,site='site',channel_id='old',question_message_id='old'))
        self.assertEqual(self.f.send().status_code,200)
        with self.assertRaisesRegex(RetirementOperationConflict, 'existing Raven evidence'):
            self.run_cycle()
        with self.f.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob,legacy)); self.assertIsNotNone(session.get(RagChatJob,self.f.mine))
            self.assertIsNone(session.get(RetirementSQLReceipt,'operation-123'))
