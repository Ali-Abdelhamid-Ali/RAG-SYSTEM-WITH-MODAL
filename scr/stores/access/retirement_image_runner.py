"""Resume cleanup of durably reserved mobile question images."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding, require_image_data


def run_retirement_image_cleanup(session_factory, *, reference: str, image_store, image_root: str, image_data) -> int:
    """Erase all known matching reservations; historical completeness is separate."""
    require_image_data(image_data)
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("retirement operation is unavailable")
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        rows = image_data.reservation_states(session, binding)
    if any(state not in {"reserved", "cleaned"} for _, state in rows):
        raise RetirementOperationConflict("image reservation needs reconciliation")
    pending = [reservation_id for reservation_id, state in rows if state == "reserved"]
    for reservation_id in pending:
        image_data.erase_reserved(session_factory, root=image_root, store=image_store,
                             reservation_id=reservation_id, reference=reference)
    return len(pending)
