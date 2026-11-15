"""Private trace inventory preserves NULL scope, exact owners and locked reads."""
from dataclasses import FrozenInstanceError, asdict
from datetime import datetime
from uuid import UUID
import pytest
from sqlalchemy import event
from retirement_sql_fixture import SQLFinalizerFixture
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_trace import RetirementTraceInventory
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.shared.retirement_erasure_ports import RetirementBinding
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from scr.stores.library.retirement_trace_data import trace_inventory_rows
from scr.stores.access.retirement_trace_inventory import capture_trace_inventory
from scr.shared.retirement_contract import RetirementOperationConflict


class LibraryTraceDataTest(SQLFinalizerFixture):
    def seed(self):
        now = datetime(2026, 1, 2, 3, 4, 5)
        for index, (owner, epoch, scope) in enumerate((
            (self.owner, self.epoch, 'private'), (self.owner, None, 'private'),
            (self.owner, 'b' * 64, 'private'), (self.owner.upper(), self.epoch, 'private'),
            (self.owner, self.epoch, 'shared')), 1):
            with self.factory.begin() as session:
                resource, version, job = (UUID(int=index + offset) for offset in (0, 10, 20))
                session.add(RagLibraryResource(id=resource, scope=scope, owner_user_id=owner,
                    owner_identity_epoch=epoch, course_ref='course', title='content', created_by_user_id=owner))
                session.flush()
                session.add(RagLibraryVersion(id=version, resource_id=resource, version_number=1,
                    state='ready', original_retention='private', created_by_user_id=owner))
                session.flush()
                session.add(RagLibraryJob(id=job, resource_id=resource, version_id=version,
                    job_key=job.hex, kind='index', state='pending', attempts=2,
                    traceparent='known-trace', created_at=now, available_at=now))

    def test_snapshot_matches_digest_captured_from_e99fa13_before_extraction(self):
        self.seed()
        for model in (RetirementTraceInventory, RetirementRavenManifest, RetirementRavenReceipt):
            model.__table__.create(self.engine, checkfirst=True)
        digest = capture_trace_inventory(self.factory, reference='operation-123', barrier_token=self.token,
            ledger_root=self.tmp.name, job_data=RetirementJobData(), library_data=LibraryLifecycleData())
        assert digest == '149508c1614d36ed58bf03a553e058936945a82cdb5492240cc7f08c64684e5d'

    def test_exact_scope_and_immutable_values_preserve_four_query_locks(self):
        connection = self.engine.raw_connection()
        try:
            connection.driver_connection.create_collation('utf8mb4_unicode_ci',
                lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()))
        finally:
            connection.close()
        self.seed()
        statements = []
        with self.factory() as session:
            @event.listens_for(session, 'do_orm_execute')
            def capture(state):
                statements.append(state.statement)
            rows = trace_inventory_rows(session, RetirementBinding('operation-123', 'site', self.owner, self.epoch))
        assert set(rows.version_ids) == {str(UUID(int=11)), str(UUID(int=12))}
        assert rows.excluded_job_ids == (str(UUID(int=23)),)
        assert {row.job_id for row in rows.ingestion_jobs} == {str(UUID(int=21)), str(UUID(int=22))}
        job = next(row for row in rows.ingestion_jobs if row.job_id == str(UUID(int=21)))
        assert asdict(job) == dict(job_id=str(UUID(int=21)),
            resource_id=str(UUID(int=1)), version_id=str(UUID(int=11)), kind='index', attempts=2,
            traceparent='known-trace', created_at='2026-01-02 03:04:05', available_at='2026-01-02 03:04:05')
        with pytest.raises(FrozenInstanceError):
            rows.ingestion_jobs[0].kind = 'changed'
        assert len(statements) == 4
        assert [stmt._for_update_arg is not None for stmt in statements] == [True, False, True, True]
        assert [next(iter(stmt.get_final_froms())).name for stmt in statements] == [
            'rag_library_resources', 'rag_library_jobs', 'rag_library_versions', 'rag_library_jobs']


def test_missing_trace_inventory_provider_refuses_before_session():
    def no_session():
        raise AssertionError('must not open database')
    with pytest.raises(RetirementOperationConflict, match='library provider unavailable'):
        capture_trace_inventory(no_session, reference='operation-123', barrier_token=None,
            ledger_root='/unused', job_data=RetirementJobData(), library_data=object())
