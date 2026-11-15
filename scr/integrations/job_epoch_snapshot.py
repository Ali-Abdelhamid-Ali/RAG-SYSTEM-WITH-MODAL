"""Read the epoch of an existing deterministic native job without rebinding it."""
from scr.DB.models.rag_chat_job import RagChatJob


def stored_job_epoch(session_factory, job_id):
    """Return (exists, epoch), preserving NULL for a pre-epoch job.

    The acceptance repository still validates the complete source identity and
    detects conflicts; a lookup here grants no authority to use the job.
    """
    with session_factory() as session:
        job = session.get(RagChatJob, job_id)
        return (False, None) if job is None else (True, job.owner_identity_epoch)
