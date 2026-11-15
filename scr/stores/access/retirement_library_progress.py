"""Advance retirement only on durable evidence from the existing library worker.

This proves library job completion, not upload fencing, historical ownership,
checkpoint erasure, or the safety of the existing user-wide SQL purge.
"""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_upload_progress import private_uploads_settled


def advance_retirement_library(session, *, reference: str, library_data) -> str:
    """Keep cleaning until matching resources have complete cleanup receipts."""
    require_library_data(library_data)
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if operation is None or operation.state not in {"cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
        raise RetirementOperationConflict("retirement cleanup has not been staged")
    if not private_uploads_settled(session, operation):
        operation.state = "cleaning"
        return operation.state
    binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    if not library_data.is_complete(session, binding):
        operation.state = "cleaning"
        return operation.state
    operation.state = "library_jobs_completed"
    session.flush()
    return operation.state
