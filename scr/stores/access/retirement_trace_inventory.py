"""Capture trace source identifiers before library and job rows are cleaned."""
from hashlib import sha256
import json
from sqlalchemy import or_, select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_trace import RetirementTraceInventory
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import require_job_data
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_job_binding import bind_retirement_jobs
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.trace_attempt_ledger import TraceAttemptLedger


def capture_trace_inventory(session_factory, *, reference, barrier_token, ledger_root, job_data):
    """Persist snapshot under the subject lock; no provider cleanup is claimed."""
    require_job_data(job_data)
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference):
        raise RetirementOperationConflict('exclusive retirement barrier required')
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None:
            raise RetirementOperationConflict('retirement operation unavailable')
        scope = operation.site, operation.owner_user_id, operation.identity_epoch
        subject = lock_retirement_subject(session, site=scope[0], owner_user_id=scope[1])
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
        if (operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch) != scope
                or subject.active_reference != reference or operation.state in ('complete', 'sql_pass_completed')):
            raise RetirementOperationConflict('retirement subject fence unavailable')
        drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
        if drain is None or drain.revoked_at is None:
            raise RetirementOperationConflict('committed revocation receipt unavailable')
        bind_retirement_jobs(session, operation=operation, subject=subject, barrier_token=barrier_token, job_data=job_data)
        previous = session.get(RetirementTraceInventory, reference, with_for_update=True)
        if previous is not None:
            if sha256(previous.snapshot_json.encode()).hexdigest() != previous.snapshot_sha256:
                raise RetirementOperationConflict('trace inventory digest conflicts')
            return previous.snapshot_sha256
        jobs = list(session.scalars(select(RagChatJob).where(
            RagChatJob.owner_user_id == scope[1]).with_for_update()))
        jobs = [row for row in jobs if row.owner_user_id == scope[1]]
        answers = [dict(job_id=str(row.id), kind=row.kind, channel_id=row.channel_id, traceparent=row.traceparent,
                        accepted_at=str(row.accepted_at) if row.accepted_at else None)
                   for row in jobs if (row.site, row.owner_user_id, row.owner_identity_epoch) == scope]
        excluded = [str(row.id) for row in jobs if (row.site, row.owner_user_id, row.owner_identity_epoch) != scope]
        resources = list(session.scalars(select(RagLibraryResource).where(RagLibraryResource.scope == 'private',
            RagLibraryResource.owner_user_id == scope[1]).with_for_update()))
        resources = [row for row in resources if row.scope == 'private' and row.owner_user_id == scope[1]]
        ids = [row.id for row in resources if row.owner_identity_epoch in (None, scope[2])]
        excluded_resources = [row.id for row in resources if row.owner_identity_epoch not in (None, scope[2])]
        excluded.extend(str(ident) for ident in session.scalars(select(RagLibraryJob.id).where(
            RagLibraryJob.resource_id.in_(excluded_resources), RagLibraryJob.kind.in_(('index','reindex')))))
        versions = list(session.scalars(select(RagLibraryVersion).where(
            RagLibraryVersion.resource_id.in_(ids)).with_for_update()))
        library_jobs = session.scalars(select(RagLibraryJob).where(RagLibraryJob.resource_id.in_(ids),
            RagLibraryJob.kind.in_(('index', 'reindex'))).with_for_update())
        ingestion = [dict(job_id=str(row.id), resource_id=str(row.resource_id), version_id=str(row.version_id),
            kind=row.kind, attempts=row.attempts, traceparent=row.traceparent, created_at=str(row.created_at),
            available_at=str(row.available_at)) for row in library_jobs]
        markers = TraceAttemptLedger(ledger_root).list_subject(site=scope[0], owner=scope[1], epoch=scope[2])
        snapshot = dict(version=1, answer_jobs=sorted(answers, key=lambda row:row['job_id']),
            private_version_ids=sorted(str(row.id) for row in versions),
            ingestion_jobs=sorted(ingestion, key=lambda row:row['job_id']),
            excluded_job_ids=sorted(excluded), attempts=list(markers))
        payload = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
        digest = sha256(payload.encode()).hexdigest()
        session.add(RetirementTraceInventory(reference=reference, snapshot_json=payload, snapshot_sha256=digest))
        return digest
