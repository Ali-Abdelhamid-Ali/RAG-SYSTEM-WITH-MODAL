"""Bind this confirmed retirement's legacy jobs under the nominal deletion policy."""
from sqlalchemy import select
from scr.shared.retirement_erasure_ports import RetirementBinding, require_job_data
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import _Lock


def bind_retirement_jobs(session, *, operation, subject, barrier_token, job_data):
    """Bind exact NULL rows before the first manifest; caller owns the transaction."""
    require_job_data(job_data)
    reference = operation.reference
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference or subject.active_reference != reference):
        raise RetirementOperationConflict('retirement subject fence unavailable')
    binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    jobs = job_data.unbound_jobs(session, binding)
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
        job_data.origin(session, job)
    job_data.bind_unbound(session, binding, jobs)
    return len(jobs)
