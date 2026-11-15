"""SQL-only fixture: a synthetic empty provider produces real trace receipts.

This is not evidence about an external trace project. Gate behavior is tested
separately in test_retirement_trace_service.py.
"""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from types import SimpleNamespace
from uuid import UUID
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)
from scr.stores.access.retirement_trace_service import TraceRetirementService
from retirement_sql_fixture import SQLFinalizerFixture


class EmptySyntheticProvider:
    def read_project(self, **kwargs): return SimpleNamespace(id=UUID(int=1))
    def request_with_retries(self, method, path, **kwargs):
        return SimpleNamespace(json=lambda: {'runs':[]})


class SyntheticRedactor:
    def student_pseudonym(self, owner): return 'synthetic-student'
    def redact_attributes(self, value): return {'conversation_pseudonym':'synthetic-conversation'}


def create_synthetic_trace_tables(engine):
    for model in (RetirementTraceInventory, RetirementTraceProviderInventory,
                  RetirementTraceReceipt, RetirementTraceScopeReceipt):
        model.__table__.create(engine, checkfirst=True)


def synthetic_empty_trace_service(root):
    return TraceRetirementService(client=EmptySyntheticProvider(), project_name='synthetic-only',
        project_fingerprint='a'*64, redactor=SyntheticRedactor(), ledger_root=str(root))


class SyntheticSQLFinalizerFixture(SQLFinalizerFixture):
    def setUp(self):
        super().setUp()
        create_synthetic_trace_tables(self.engine)
        self.synthetic_trace = synthetic_empty_trace_service(self.tmp.name)

    def ensure_synthetic_trace_receipt(self):
        from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
        RetirementRavenManifest.__table__.create(self.engine, checkfirst=True)
        RetirementRavenReceipt.__table__.create(self.engine, checkfirst=True)
        with self.factory() as session:
            if session.get(RetirementTraceScopeReceipt, 'operation-123') is not None:
                return 'trace_cleanup_completed'
        return self.synthetic_trace.run(self.factory, reference='operation-123', barrier_token=self.token, job_data=RetirementJobData(), library_data=LibraryLifecycleData())

    def run_final(self):
        self.ensure_synthetic_trace_receipt()
        return super().run_final()


def record_synthetic_raven_receipt(factory, *, reference, barrier_token):
    """SQL-only fixture; signed HTTP and College inventory are tested separately."""
    import json
    from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
    from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
    from scr.stores.access.retirement_raven_digest import SCOPE, current_raven_manifest_digest
    from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
    stage_raven_job_manifest(factory, reference=reference, barrier_token=barrier_token, job_data=RetirementJobData())
    with factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        digest = current_raven_manifest_digest(session, operation, job_data=RetirementJobData())
        session.add(RetirementRavenReceipt(reference=reference, manifest_digest=digest,
            signed_ack=json.dumps({'scope': SCOPE, 'key_id': 'synthetic-only', 'body_sha256': 'a' * 64})))
