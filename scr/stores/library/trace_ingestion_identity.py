"""Resolve the existing reservation/resource binding for private trace delivery."""
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource


class IngestionTraceIdentity:
    def __init__(self, session_factory):
        self.sessions = session_factory

    def __call__(self, record):
        with self.sessions() as session:
            reservation = session.get(PrivateUploadReservation, record.version_id)
            resource = session.get(RagLibraryResource, record.resource_id)
            if (reservation is None or resource is None or resource.scope != 'private'
                    or reservation.resource_id != record.resource_id
                    or reservation.owner_user_id != record.owner_user_id
                    or resource.owner_user_id != record.owner_user_id
                    or not reservation.site or not reservation.identity_epoch
                    or resource.owner_identity_epoch != reservation.identity_epoch):
                return None
            return reservation.site, reservation.identity_epoch
