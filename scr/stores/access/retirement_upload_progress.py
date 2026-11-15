"""Conservative check that every durable private-file reservation is settled."""
from sqlalchemy import select
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryVersion


def private_uploads_settled(session, operation) -> bool:
    rows = session.scalars(select(PrivateUploadReservation).where(
        PrivateUploadReservation.site == operation.site,
        PrivateUploadReservation.owner_user_id == operation.owner_user_id,
        PrivateUploadReservation.identity_epoch == operation.identity_epoch,
    ).with_for_update())
    for row in rows:
        if row.state == "cleaned":
            continue
        if row.state != "attached":
            return False
        version = session.get(RagLibraryVersion, row.version_id, with_for_update=True)
        if version is None or version.resource_id != row.resource_id:
            return False
        if version.state != "deleted" and version.original_relative_path != row.relative_path:
            return False
    return True
