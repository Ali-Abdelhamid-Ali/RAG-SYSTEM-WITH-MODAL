"""Resumable retirement preparation; deliberately does not complete or purge."""
from dataclasses import dataclass
from scr.stores.access.retirement_cache_expiry import advance_cache_expiry
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.stores.access.retirement_image_runner import run_retirement_image_cleanup
from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery


@dataclass(frozen=True, slots=True)
class RetirementCycleResult:
    state: str
    recovered_uploads: int
    cleaned_images: int


def run_retirement_cycle(session_factory, *, reference: str, original_store, image_store,
                         image_root: str, semantic_root: str, worker_barrier, checkpoint_store=None,
                         retry_failed: bool = False) -> RetirementCycleResult:
    """Take the exclusive worker barrier before any cleanup pass."""
    if type(retry_failed) is not bool:
        raise ValueError("retry_failed must be boolean")
    token = worker_barrier.acquire_retirement(reference=reference)
    if token is None:
        return RetirementCycleResult("worker_drain_pending", 0, 0)
    try:
        return _run_cycle(session_factory, reference=reference, original_store=original_store,
            image_store=image_store, image_root=image_root, semantic_root=semantic_root, retry_failed=retry_failed,
            checkpoint_store=checkpoint_store, barrier_token=token)
    finally:
        token.close()


def _run_cycle(session_factory, *, reference, original_store, image_store, image_root, semantic_root,
               retry_failed, checkpoint_store, barrier_token):
    """Internal shared runner: caller holds the exclusive token until return."""
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference):
        raise RetirementOperationConflict("exclusive retirement barrier is unavailable")
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"accepted", "cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("retirement operation is unavailable")
        state = operation.state
    uploads = 0
    if state in {"accepted", "cleaning"}:
        uploads = run_retirement_upload_recovery(session_factory, reference=reference, original_store=original_store)
        if state == "accepted" or retry_failed:
            with session_factory.begin() as session:
                stage_retirement_library_cleanup(session, reference=reference)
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
    # Legacy checkpoint/image inventories and historical roots remain unproven.
    return RetirementCycleResult("legacy_evidence_pending", uploads, images)
