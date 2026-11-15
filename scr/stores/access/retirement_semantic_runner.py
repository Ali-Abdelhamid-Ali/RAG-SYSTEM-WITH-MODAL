"""Resumable, per-version orchestration of the semantic checkpoint sweep."""
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_semantic_progress import advance_retirement_semantic
from scr.stores.access.retirement_semantic_sweep import sweep_retired_semantic_version


def run_retirement_semantic_sweep(session_factory, *, reference: str, root: str, library_data) -> str:
    """Sweep known matching versions, then recheck all receipts and library jobs.

    Each version is committed separately, so interruption safely resumes. The
    caller must prove the configured root inventory and fence all writers.
    """
    require_library_data(library_data)
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"library_jobs_completed", "semantic_swept"}:
            raise RetirementOperationConflict("library cleanup jobs are not complete")
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        versions = library_data.semantic_version_ids(session, binding)
    for version_id in versions:
        sweep_retired_semantic_version(session_factory, reference=reference, version_id=version_id, root=root, library_data=library_data)
    with session_factory() as session:
        with session.begin():
            return advance_retirement_semantic(session, reference=reference, root=root, library_data=library_data)
