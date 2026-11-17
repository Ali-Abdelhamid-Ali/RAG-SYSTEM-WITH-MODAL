"""Stage existing library cleanup jobs for an approved retirement operation.

The caller owns and commits the transaction. This component neither purges SQL
nor proves that uploads, workers, legacy checkpoints or other stores are fenced.
"""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.shared.retirement_contract import RetirementOperationConflict


def stage_retirement_library_cleanup(session, *, reference: str, library_data) -> int:
    """Queue or retry cleanup for proven private resources, atomically."""
    require_library_data(library_data)
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if operation is None or operation.state not in {"accepted", "cleaning"}:
        raise RetirementOperationConflict("retirement operation is unavailable")
    binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    if not library_data.uploads_settled(session, binding):
        raise RetirementOperationConflict("private upload recovery is pending")
    total = library_data.stage(session, binding)
    operation.state = "cleaning"
    session.flush()
    return total
