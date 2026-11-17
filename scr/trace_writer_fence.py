"""Hold the subject barrier through private trace delivery and SDK drain."""
from dataclasses import replace
from scr.trace_attempt_ledger import TraceAttemptLedger


class TraceWriterFence:
    def __init__(self, barrier, *, ingestion_identity_reader=None, ledger=None):
        self.barrier, self.ingestion_identity_reader = barrier, ingestion_identity_reader
        self.ledger = ledger if ledger is not None else TraceAttemptLedger(barrier._root)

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
        if not callable(self.ingestion_identity_reader):
            return False
        identity = self.ingestion_identity_reader(record)
        if identity is None:
            return False
        site, epoch = identity
        token = self.barrier.acquire_worker(site=site, owner_user_id=record.owner_user_id, identity_epoch=epoch)
        if token is None:
            return False
        try:
            if self.ingestion_identity_reader(record) != identity:
                return False
            emit(replace(record, identity_site=site, identity_epoch=epoch))
            return True
        finally:
            token.close()
