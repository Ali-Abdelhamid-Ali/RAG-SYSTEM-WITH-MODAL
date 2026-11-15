"""Resumable scoped retirement cleanup; does not complete the account."""
from dataclasses import dataclass
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.stores.access.retirement_cache_expiry import advance_cache_expiry
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_image_runner import run_retirement_image_cleanup
from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_binding import bind_retirement_library_legacy
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_operation import RetirementOperationConflict, lock_retirement_subject
from scr.stores.access.retirement_job_images import erase_current_job_images
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery
from scr.stores.access.retirement_raven_progress import advance_known_raven_references
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_legacy_progress import legacy_evidence_status
from scr.stores.access.retirement_sql_finalizer import finalize_retirement_sql
from scr.stores.access.retirement_trace_evidence import require_trace_scope_receipt


@dataclass(frozen=True, slots=True)
class RetirementCycleResult:
    state: str
    recovered_uploads: int
    cleaned_images: int


def run_retirement_cycle(session_factory, *, reference: str, original_store, image_store,
                         image_root: str, semantic_root: str, worker_barrier, checkpoint_store=None,
                         retry_failed: bool = False, trace_service=None, tenant_scope=None, ports) -> RetirementCycleResult:
    """Take the exclusive worker barrier before any cleanup pass."""
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement SQL provider unavailable')
    ports.validate_sql()
    if type(retry_failed) is not bool:
        raise ValueError("retry_failed must be boolean")
    token = worker_barrier.acquire_retirement(reference=reference)
    if token is None:
        return RetirementCycleResult("worker_drain_pending", 0, 0)
    try:
        return _run_cycle(session_factory, reference=reference, original_store=original_store,
            image_store=image_store, image_root=image_root, semantic_root=semantic_root, retry_failed=retry_failed,
            checkpoint_store=checkpoint_store, barrier_token=token, trace_service=trace_service, tenant_scope=tenant_scope, ports=ports)
    finally:
        token.close()


def _run_cycle(session_factory, *, reference, original_store, image_store, image_root, semantic_root,
               retry_failed, checkpoint_store, barrier_token, trace_service=None, tenant_scope=None, ports):
    """Internal shared runner: caller holds the exclusive token until return."""
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference):
        raise RetirementOperationConflict("exclusive retirement barrier is unavailable")
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is not None and operation.state == "sql_pass_completed":
            if session.get(RetirementSQLReceipt, reference) is None:
                raise RetirementOperationConflict("SQL receipt unavailable")
            state = "sql_pass_completed"
        elif operation is None or operation.state not in {"accepted", "cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("retirement operation is unavailable")
        else:
            state = operation.state
    if state == "sql_pass_completed":
        with session_factory() as session:
            try:
                require_trace_scope_receipt(session, reference)
            except RetirementOperationConflict:
                return RetirementCycleResult("sql_pass_completed_trace_pending", 0, 0)
        legacy = legacy_evidence_status(session_factory, reference=reference)
        return RetirementCycleResult("sql_pass_completed_legacy_pending" if legacy == "legacy_identity_evidence_pending" else state, 0, 0)
    stage_raven_job_manifest(session_factory, reference=reference, barrier_token=barrier_token)
    if trace_service is None:
        return RetirementCycleResult("trace_cleanup_pending", 0, 0)
    trace_state = trace_service.run(session_factory, reference=reference, barrier_token=barrier_token)
    if trace_state != 'trace_cleanup_completed':
        return RetirementCycleResult(trace_state, 0, 0)
    uploads = 0
    if state in {"accepted", "cleaning"}:
        uploads = run_retirement_upload_recovery(session_factory, reference=reference, original_store=original_store)
    with session_factory.begin() as session:
        bound = bind_retirement_library_legacy(session, reference=reference, barrier_token=barrier_token)
        if state == "accepted" or bound or (state == "cleaning" and retry_failed):
            stage_retirement_library_cleanup(session, reference=reference)
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
        if subject.active_reference != reference:
            raise RetirementOperationConflict("retirement subject fence unavailable")
        erase_current_job_images(session, operation, preflight=True)
    images = run_retirement_image_cleanup(session_factory, reference=reference, image_store=image_store, image_root=image_root)
    with session_factory.begin() as session:
        state = advance_retirement_library(session, reference=reference)
    if state != "library_jobs_completed":
        return RetirementCycleResult("library_cleanup_pending", uploads, images)
    state = run_retirement_semantic_sweep(session_factory, reference=reference, root=semantic_root)
    if state != "semantic_swept":
        return RetirementCycleResult("semantic_evidence_pending", uploads, images)
    if checkpoint_store is None:
        return RetirementCycleResult("checkpoint_store_pending", uploads, images)
    sweep_retirement_checkpoints(session_factory, reference=reference, checkpoint_store=checkpoint_store,
                                 barrier_token=barrier_token)
    cache_state = advance_cache_expiry(session_factory, reference=reference, barrier_token=barrier_token)
    if cache_state != "cache_expired":
        return RetirementCycleResult(cache_state, uploads, images)
    raven = advance_known_raven_references(session_factory, reference=reference, barrier_token=barrier_token)
    if raven != "known_raven_references_removed":
        return RetirementCycleResult(raven, uploads, images)
    legacy = legacy_evidence_status(session_factory, reference=reference)
    # This removes only independently attributed SQL, never completes the account.
    finalize_retirement_sql(session_factory, reference=reference, barrier_token=barrier_token, semantic_root=semantic_root, image_store=image_store, image_root=image_root, tenant_scope=tenant_scope, ports=ports)
    return RetirementCycleResult("sql_pass_completed_legacy_pending" if legacy == "legacy_identity_evidence_pending" else "sql_pass_completed", uploads, images)
