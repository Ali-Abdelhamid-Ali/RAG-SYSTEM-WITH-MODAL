"""Hold the subject barrier through private trace delivery and SDK drain."""
from dataclasses import replace
from scr.trace_attempt_ledger import TraceAttemptLedger
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.rag_library import RagLibraryResource


class TraceWriterFence:
    def __init__(self, barrier, session_factory, *, ledger=None):
        self.barrier, self.sessions = barrier, session_factory
        self.ledger = ledger if ledger is not None else TraceAttemptLedger(barrier._root)

    def _ingestion_identity(self, record):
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

    def answer(self, record, reload, emit):
        if not record.identity_epoch:
            return False
        token = self.barrier.acquire_worker(site=record.site, owner_user_id=record.owner_user_id, identity_epoch=record.identity_epoch)
        if token is None:
            return False
        try:
            current = reload(record.job_id)
            if (current is None or (current.job_id, current.site, current.owner_user_id, current.identity_epoch) !=
                    (record.job_id, record.site, record.owner_user_id, record.identity_epoch)):
                return False
            emit(current)
            return True
        finally:
            token.close()

    def ingestion(self, record, emit):
        identity = self._ingestion_identity(record)
        if identity is None:
            return False
        site, epoch = identity
        token = self.barrier.acquire_worker(site=site, owner_user_id=record.owner_user_id, identity_epoch=epoch)
        if token is None:
            return False
        try:
            if self._ingestion_identity(record) != identity:
                return False
            emit(replace(record, identity_site=site, identity_epoch=epoch))
            return True
        finally:
            token.close()
