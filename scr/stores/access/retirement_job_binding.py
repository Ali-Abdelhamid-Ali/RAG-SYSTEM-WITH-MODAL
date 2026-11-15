"""Bind this confirmed retirement's legacy jobs under the nominal deletion policy."""
from sqlalchemy import select
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_raven_origin import classify_job_origin
from scr.stores.access.retirement_worker_barrier import _Lock


def bind_retirement_jobs(session, *, operation, subject, barrier_token):
    """Bind exact NULL rows before the first manifest; caller owns the transaction."""
    reference = operation.reference
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference or subject.active_reference != reference):
        raise RetirementOperationConflict('retirement subject fence unavailable')
    candidates = list(session.scalars(select(RagChatJob).where(
        RagChatJob.site == operation.site, RagChatJob.owner_user_id == operation.owner_user_id,
        RagChatJob.owner_identity_epoch.is_(None)).with_for_update()))
    jobs = [job for job in candidates if (job.site, job.owner_user_id) ==
            (operation.site, operation.owner_user_id)]
    if not jobs:
        return 0
    receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
    if receipt is None or receipt.revoked_at is None:
        raise RetirementOperationConflict('committed revocation receipt unavailable')
    previous = session.scalar(select(RetirementRavenManifest.job_id).where(
        RetirementRavenManifest.reference == reference).limit(1).with_for_update())
    if previous is not None or session.get(RetirementRavenReceipt, reference, with_for_update=True) is not None:
        raise RetirementOperationConflict('existing Raven evidence prevents legacy job binding')
    for job in jobs:
        classify_job_origin(session, job)
    for job in jobs:
        job.owner_identity_epoch = operation.identity_epoch
    session.flush()
    return len(jobs)
