"""Current-project trace inventory, staged plan, retry, and SQL gate on SQLite."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from types import SimpleNamespace
from uuid import uuid4
from langsmith.utils import LangSmithNotFoundError
from retirement_sql_fixture import SQLFinalizerFixture
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_trace_evidence import require_trace_scope_receipt
from scr.stores.access.retirement_trace_service import TraceRetirementService


class Redactor:
    def student_pseudonym(self, owner): return 'student-pseudo'
    def redact_attributes(self, value): return {'conversation_pseudonym':'conversation-pseudo'}


class Provider:
    def __init__(self, project, row): self.project=project; self.row=row; self.fail_delete=False; self.calls=0; self.requests=[]
    def read_project(self, **kwargs): return SimpleNamespace(id=self.project)
    def list_runs(self, **kwargs): return [self.row] if self.row else []
    def list_feedback(self, **kwargs): return []
    def read_feedback(self, ident): raise LangSmithNotFoundError('absent')
    def request_with_retries(self, method, path, **kwargs):
        if path == '/runs/query':
            return SimpleNamespace(json=lambda: {'runs': [self.row] if self.row else []})
        self.calls += 1
        self.requests.append((path, kwargs['request_kwargs']['json']))
        self.row = None
        if self.fail_delete: raise TimeoutError('response lost')


class TraceServiceTest(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        for model in (RetirementTraceInventory, RetirementTraceProviderInventory, RetirementTraceReceipt,
                      RetirementTraceScopeReceipt): model.__table__.create(self.engine)
        self.project, self.job, self.root = uuid4(), uuid4(), uuid4()
        with self.factory.begin() as session:
            session.add(RagChatJob(id=self.job, job_key=self.job.hex, kind='answer', owner_user_id=self.owner,
                owner_identity_epoch=self.epoch, site='site', channel_id='channel', question_message_id='question'))
        self.row = SimpleNamespace(id=self.root, trace_id=self.root, session_id=self.project, parent_run_id=None,
            name='rag_answer_job', extra={'metadata':{'job_id':str(self.job), 'student_pseudonym':'student-pseudo',
                                                     'conversation_pseudonym':'conversation-pseudo'}})
        self.provider=Provider(self.project,self.row)
        self.service=TraceRetirementService(client=self.provider,project_name='synthetic',project_fingerprint='a'*64,
                                             redactor=Redactor(),ledger_root=self.tmp.name)
    def run_service(self):
        return self.service.run(self.factory,reference='operation-123',barrier_token=self.token, job_data=RetirementJobData(), library_data=LibraryLifecycleData())
    def test_inventory_delete_and_gate_replay(self):
        with self.factory.begin() as session:
            with self.assertRaises(RetirementOperationConflict): require_trace_scope_receipt(session,'operation-123')
        self.assertEqual(self.run_service(),'trace_cleanup_completed')
        with self.factory.begin() as session:
            require_trace_scope_receipt(session,'operation-123')
            self.assertIsNotNone(session.get(RetirementTraceInventory,'operation-123'))
            self.assertEqual(session.get(RetirementTraceReceipt,('operation-123',str(self.root))).phase,'removed')
        self.assertEqual(self.run_service(),'trace_cleanup_completed'); self.assertEqual(self.provider.calls,1)
    def test_final_sql_waits_for_verified_trace_cleanup(self):
        with self.assertRaisesRegex(RetirementOperationConflict, 'trace cleanup evidence unavailable'):
            self.run_final()
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob,self.job))
        self.assertEqual(self.run_service(),'trace_cleanup_completed')
        self.assertEqual(self.run_final()['jobs'],1)
        with self.factory() as session:
            self.assertIsNone(session.get(RagChatJob,self.job))

    def test_unknown_attempt_prevents_cleanup(self):
        self.service.ledger.begin(site='site',owner=self.owner,epoch=self.epoch,project_fingerprint='a'*64,
            root_id=self.root,job_id=self.job,kind='answer')
        with self.assertRaisesRegex(ValueError, 'reconciliation'): self.run_service()
        self.assertEqual(self.provider.calls,0)
        with self.factory() as session:
            self.assertIsNotNone(session.get(RagChatJob,self.job))
            self.assertIsNone(session.get(RetirementTraceScopeReceipt,'operation-123'))

    def test_late_unknown_blocks_replay_and_sql(self):
        self.assertEqual(self.run_service(), 'trace_cleanup_completed')
        self.service.ledger.begin(site='site', owner=self.owner, epoch=self.epoch,
            project_fingerprint='a'*64, root_id=self.root, job_id=self.job, kind='answer')
        with self.assertRaisesRegex(ValueError, 'reconciliation'): self.run_service()
        with self.assertRaisesRegex(RetirementOperationConflict, 'reconciliation'): self.run_final()

    def test_accepted_missing_root_is_deleted_exactly_and_retried(self):
        marker = self.service.ledger.begin(site='site', owner=self.owner, epoch=self.epoch,
            project_fingerprint='a'*64, root_id=self.root, job_id=self.job, kind='answer')
        self.service.ledger.accepted(marker)
        self.provider.row = None
        self.provider.fail_delete = True
        with self.assertRaises(TimeoutError): self.run_service()
        with self.factory() as session:
            self.assertEqual(session.get(RetirementTraceReceipt, ('operation-123', str(self.root))).phase, 'prepared')
            self.assertIsNone(session.get(RetirementTraceScopeReceipt, 'operation-123'))
        self.provider.fail_delete = False
        self.assertEqual(self.run_service(), 'trace_cleanup_completed')
        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.provider.requests, [('/api/v1/runs/delete',
            {'session_id':str(self.project), 'trace_ids':[str(self.root)]})] * 2)

    def test_response_lost_keeps_plan_and_retries_absence(self):
        self.provider.fail_delete=True
        with self.assertRaises(TimeoutError): self.run_service()
        with self.factory() as session:
            self.assertEqual(session.get(RetirementTraceReceipt,('operation-123',str(self.root))).phase,'prepared')
            self.assertIsNone(session.get(RetirementTraceScopeReceipt,'operation-123'))
        self.provider.fail_delete=False
        self.assertEqual(self.run_service(),'trace_cleanup_completed')
