"""Resume cleanup of durably reserved mobile question images."""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.stores.access.retirement_operation import RetirementOperationConflict


def run_retirement_image_cleanup(session_factory, *, reference: str, image_store, image_root: str) -> int:
    """Erase all known matching reservations; historical completeness is separate."""
    from scr.integrations.assistant_mobile.question_image_reservation import erase_reserved_image
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("retirement operation is unavailable")
        rows = list(session.execute(select(QuestionImageReservation.id, QuestionImageReservation.state).where(
            QuestionImageReservation.site == operation.site,
            QuestionImageReservation.owner_user_id == operation.owner_user_id,
            QuestionImageReservation.identity_epoch == operation.identity_epoch,
        ).order_by(QuestionImageReservation.id)))
    if any(state not in {"reserved", "cleaned"} for _, state in rows):
        raise RetirementOperationConflict("image reservation needs reconciliation")
    pending = [reservation_id for reservation_id, state in rows if state == "reserved"]
    for reservation_id in pending:
        erase_reserved_image(session_factory, root=image_root, store=image_store,
                             reservation_id=reservation_id, reference=reference)
    return len(pending)
