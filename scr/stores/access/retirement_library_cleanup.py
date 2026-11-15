"""Stage existing library cleanup jobs for an approved retirement operation.

The caller owns and commits the transaction. This component neither purges SQL
nor proves that uploads, workers, legacy checkpoints or other stores are fenced.
"""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_library import RagLibraryResource
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_upload_progress import private_uploads_settled
from scr.stores.library.contracts import LibraryActor
from scr.stores.library.core import LibraryRepository


def stage_retirement_library_cleanup(session, *, reference: str) -> int:
    """Queue or retry cleanup for proven private resources, atomically."""
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if operation is None or operation.state not in {"accepted", "cleaning"}:
        raise RetirementOperationConflict("retirement operation is unavailable")
    if not private_uploads_settled(session, operation):
        raise RetirementOperationConflict("private upload recovery is pending")
    resources = list(session.scalars(select(RagLibraryResource).where(
        RagLibraryResource.scope == "private",
        RagLibraryResource.owner_user_id == operation.owner_user_id,
        RagLibraryResource.owner_identity_epoch == operation.identity_epoch,
    ).order_by(RagLibraryResource.id).with_for_update()))
    # Unbound legacy and other epochs are neither selected nor modified.
    repository = LibraryRepository(session)
    total = 0
    for resource in resources:
        if resource.owner_identity_epoch != operation.identity_epoch or resource.publication_state == "deleted":
            continue
        actor = LibraryActor(owner_user_id=operation.owner_user_id, roles=frozenset(),
                             allowed_course_refs=frozenset({resource.course_ref}), identity_epoch=operation.identity_epoch)
        if resource.publication_state == "deletion_pending":
            jobs = repository.resume_private_resource_deletion(actor=actor, resource_id=resource.id)
        else:
            jobs = repository.request_resource_deletion(actor=actor, resource_id=resource.id)
        total += len(jobs)
    operation.state = "cleaning"
    session.flush()
    return total
