"""Resume cleanup of private file reservations before staging library jobs."""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.library.private_upload_reservation import recover_private_upload


def run_retirement_upload_recovery(session_factory, *, reference: str, original_store) -> int:
    """Recover every known unfinished reservation; completed rows are replay-safe."""
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"accepted", "cleaning"}:
            raise RetirementOperationConflict("retirement operation is unavailable")
        ids = list(session.scalars(select(PrivateUploadReservation.version_id).where(
            PrivateUploadReservation.site == operation.site,
            PrivateUploadReservation.owner_user_id == operation.owner_user_id,
            PrivateUploadReservation.identity_epoch == operation.identity_epoch,
            PrivateUploadReservation.state == "writing",
        ).order_by(PrivateUploadReservation.version_id)))
    for version_id in ids:
        recover_private_upload(session_factory, original_store=original_store, root=str(original_store.root),
                               reference=reference, version_id=version_id)
    return len(ids)
