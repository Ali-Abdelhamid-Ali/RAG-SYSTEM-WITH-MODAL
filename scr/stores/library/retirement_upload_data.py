"""Library-owned reservation reads and recovery operations."""
from sqlalchemy import select
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryVersion
from scr.stores.library.private_upload_reservation import recover_private_upload


def writing_upload_ids(session, binding):
    return list(session.scalars(select(PrivateUploadReservation.version_id).where(
        PrivateUploadReservation.site == binding.site,
        PrivateUploadReservation.owner_user_id == binding.owner_user_id,
        PrivateUploadReservation.identity_epoch == binding.identity_epoch,
        PrivateUploadReservation.state == 'writing',
    ).order_by(PrivateUploadReservation.version_id)))


def uploads_settled(session, binding):
    rows = session.scalars(select(PrivateUploadReservation).where(
        PrivateUploadReservation.site == binding.site,
        PrivateUploadReservation.owner_user_id == binding.owner_user_id,
        PrivateUploadReservation.identity_epoch == binding.identity_epoch,
    ).with_for_update())
    for row in rows:
        if row.state == 'cleaned':
            continue
        if row.state != 'attached':
            return False
        version = session.get(RagLibraryVersion, row.version_id, with_for_update=True)
        if version is None or version.resource_id != row.resource_id:
            return False
        if version.state != 'deleted' and version.original_relative_path != row.relative_path:
            return False
    return True


def recover_upload(factory, *, store, reference, version_id):
    return recover_private_upload(factory, original_store=store, root=str(store.root),
                                  reference=reference, version_id=version_id)
