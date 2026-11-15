"""Resumable, per-version orchestration of the semantic checkpoint sweep."""
from sqlalchemy import select
from scr.shared.retirement_erasure_ports import require_library_data
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.stores.access.retirement_operation import RetirementOperationConflict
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
        versions = list(session.scalars(select(RagLibraryVersion.id).join(
            RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id
        ).where(
            RagLibraryResource.scope == "private",
            RagLibraryResource.owner_user_id == operation.owner_user_id,
            RagLibraryResource.owner_identity_epoch == operation.identity_epoch,
        ).order_by(RagLibraryVersion.id)))
    for version_id in versions:
        sweep_retired_semantic_version(session_factory, reference=reference, version_id=version_id, root=root)
    with session_factory() as session:
        with session.begin():
            return advance_retirement_semantic(session, reference=reference, root=root, library_data=library_data)
