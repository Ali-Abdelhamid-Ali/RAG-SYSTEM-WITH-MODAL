"""Run operation-scoped library cleanup under one retirement barrier."""
from sqlalchemy import and_, or_, select
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.DB.models.base import utc_now
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_coordinator import _run_cycle, RetirementCycleResult
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_exact_rows import exact_owned_rows
from scr.stores.library.worker import LibraryWorker


def _eligible_jobs(session, reference, limit):
    operation = session.get(IdentityRetirementOperation, reference)
    if operation is None:
        raise RetirementOperationConflict('retirement operation is unavailable')
    binding = (operation.site, operation.owner_user_id, operation.identity_epoch)
    subject = session.get(IdentityRetirementSubject, {
        'site': binding[0], 'owner_user_id': binding[1]}, with_for_update=True)
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
    if operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch) != binding:
        raise RetirementOperationConflict('retirement operation binding changed')
    receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
    if (subject is None or subject.active_reference != reference or receipt is None
            or receipt.revoked_at is None or operation.state == 'complete'):
        raise RetirementOperationConflict('revocation evidence or subject fence unavailable')
    resources = exact_owned_rows(session, RagLibraryResource, owner=operation.owner_user_id,
        site=operation.site, epoch=operation.identity_epoch, epoch_field='owner_identity_epoch',
        site_field=None, predicates=(RagLibraryResource.scope == 'private',))
    resource_ids = [row.id for row in resources if row.scope == 'private']
    now = utc_now()
    return tuple(session.scalars(select(RagLibraryJob.id).join(
        RagLibraryResource, RagLibraryResource.id == RagLibraryJob.resource_id).join(
        RagLibraryVersion, (RagLibraryVersion.id == RagLibraryJob.version_id)
        & (RagLibraryVersion.resource_id == RagLibraryResource.id)).where(
        RagLibraryResource.id.in_(resource_ids),
        RagLibraryJob.kind == 'cleanup',
        or_(and_(RagLibraryJob.state == 'pending', RagLibraryJob.available_at <= now),
            and_(RagLibraryJob.state == 'processing', RagLibraryJob.lease_expires_at.is_not(None),
                 RagLibraryJob.lease_expires_at <= now)),
    ).order_by(RagLibraryJob.id).limit(limit).with_for_update()))


def run_retirement_cleanup_batch(session_factory, *, reference, original_store, image_store,
                                 image_root, semantic_root, worker_barrier, hybrid_qdrant,
                                 checkpoint_store=None, retry_failed=False, limit=100, trace_service=None, tenant_scope=None, ports):
    """Limit library claims only; existing image, upload and semantic scans are unbounded."""
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement SQL provider unavailable')
    ports.validate_cycle()
    if type(limit) is not int or not 1 <= limit <= 100 or type(retry_failed) is not bool:
        raise ValueError('retirement cleanup batch bounds invalid')
    token = worker_barrier.acquire_retirement(reference=reference)
    if token is None:
        return RetirementCycleResult('worker_drain_pending', 0, 0)
    try:
        with session_factory.begin() as session:
            _eligible_jobs(session, reference, limit)
        args = dict(reference=reference, original_store=original_store, image_store=image_store,
                    image_root=image_root, semantic_root=semantic_root, checkpoint_store=checkpoint_store,
                    retry_failed=retry_failed, barrier_token=token, trace_service=trace_service, tenant_scope=tenant_scope, ports=ports)
        result = _run_cycle(session_factory, **args)
        if result.state != 'library_cleanup_pending':
            return result
        from scr.stores.access.retirement_library_reconcile import reconcile_retirement_resources
        if reconcile_retirement_resources(session_factory, reference=reference, limit=limit, library_data=ports.library_cycle.library_data):
            args['retry_failed'] = False
            after = _run_cycle(session_factory, **args)
            result = RetirementCycleResult(after.state, result.recovered_uploads + after.recovered_uploads,
                                           result.cleaned_images + after.cleaned_images)
            if result.state != 'library_cleanup_pending':
                return result
        with session_factory.begin() as session:
            jobs = _eligible_jobs(session, reference, limit)
        if not jobs:
            return result
        worker = LibraryWorker(session_factory=session_factory, pipeline=None, originals=original_store,
                               hybrid_qdrant=hybrid_qdrant, allowed_cleanup_job_ids=frozenset(jobs),
                               semantic_checkpoint_root=semantic_root)
        for _ in jobs:
            outcome = worker.run_once()
            if outcome.outcome != 'completed':
                break
        reconcile_retirement_resources(session_factory, reference=reference, limit=limit, library_data=ports.library_cycle.library_data)
        args['retry_failed'] = False
        after = _run_cycle(session_factory, **args)
        return RetirementCycleResult(after.state, result.recovered_uploads + after.recovered_uploads,
                                     result.cleaned_images + after.cleaned_images)
    finally:
        token.close()
