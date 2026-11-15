"""Run operation-scoped library cleanup under one retirement barrier."""
from scr.stores.access.retirement_library_reconcile import reconcile_retirement_resources
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.stores.access.retirement_cleanup_admission import eligible_cleanup_jobs as _eligible_jobs
from scr.stores.access.retirement_coordinator import _run_cycle, RetirementCycleResult
from scr.shared.retirement_contract import RetirementOperationConflict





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
            _eligible_jobs(session, reference, limit, ports.library_cycle.library_data)
        args = dict(reference=reference, original_store=original_store, image_store=image_store,
                    image_root=image_root, semantic_root=semantic_root, checkpoint_store=checkpoint_store,
                    retry_failed=retry_failed, barrier_token=token, trace_service=trace_service, tenant_scope=tenant_scope, ports=ports)
        result = _run_cycle(session_factory, **args)
        if result.state != 'library_cleanup_pending':
            return result
        if reconcile_retirement_resources(session_factory, reference=reference, limit=limit, library_data=ports.library_cycle.library_data):
            args['retry_failed'] = False
            after = _run_cycle(session_factory, **args)
            result = RetirementCycleResult(after.state, result.recovered_uploads + after.recovered_uploads,
                                           result.cleaned_images + after.cleaned_images)
            if result.state != 'library_cleanup_pending':
                return result
        with session_factory.begin() as session:
            jobs = _eligible_jobs(session, reference, limit, ports.library_cycle.library_data)
        if not jobs:
            return result
        ports.library_cycle.library_data.run_cleanup_jobs(session_factory, jobs=jobs, original_store=original_store,
            hybrid_qdrant=hybrid_qdrant, semantic_root=semantic_root)
        reconcile_retirement_resources(session_factory, reference=reference, limit=limit, library_data=ports.library_cycle.library_data)
        args['retry_failed'] = False
        after = _run_cycle(session_factory, **args)
        return RetirementCycleResult(after.state, result.recovered_uploads + after.recovered_uploads,
                                     result.cleaned_images + after.cleaned_images)
    finally:
        token.close()
