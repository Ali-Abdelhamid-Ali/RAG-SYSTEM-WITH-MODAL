"""Capture attributable job references without claiming Raven privacy or deletion."""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_erasure_ports import RetirementBinding, require_job_data
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.access.retirement_job_binding import bind_retirement_jobs

_FIELDS = ('site', 'owner_user_id', 'identity_epoch', 'channel_id', 'question_message_id',
           'raven_reply_message_id', 'source_kind')


def stage_raven_job_manifest(session_factory, *, reference, barrier_token, job_data):
    """Idempotently retain exact scoped job references under the exclusive barrier.

    Only exact persisted mobile bindings are classified; remaining jobs stay unclassified.
    Missing jobs do not prove an empty Raven inbox;
    the signed receipt requires separate verified removal.
    """
    require_job_data(job_data)
    if not isinstance(barrier_token, _Lock) or barrier_token.fd is None or barrier_token.retirement_reference != reference:
        raise RetirementOperationConflict('exclusive retirement barrier required')
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None:
            raise RetirementOperationConflict('retirement operation unavailable')
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
        if operation is None or operation.state not in {'accepted', 'cleaning', 'library_jobs_completed', 'semantic_swept', 'known_checkpoints_swept'}:
            raise RetirementOperationConflict('retirement operation is not active')
        if subject.active_reference != reference:
            raise RetirementOperationConflict('retirement subject fence unavailable')
        bind_retirement_jobs(session, operation=operation, subject=subject, barrier_token=barrier_token, job_data=job_data)
        scope = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        jobs = job_data.current_jobs(session, scope)
        for job in jobs:
            binding = {'site': operation.site, 'owner_user_id': operation.owner_user_id,
                'identity_epoch': operation.identity_epoch, 'channel_id': job.channel_id,
                'question_message_id': job.question_message_id, 'raven_reply_message_id': job.raven_reply_message_id,
                'source_kind': job_data.origin(session, job)}
            if any(not isinstance(binding[k], str) or not binding[k] for k in ('channel_id', 'question_message_id')):
                raise RetirementOperationConflict('Raven reference is unavailable')
            row = session.get(RetirementRavenManifest, (reference, str(job.id)), with_for_update=True)
            if row is None:
                session.add(RetirementRavenManifest(reference=reference, job_id=str(job.id), **binding))
            elif any(getattr(row, key) != binding[key] for key in _FIELDS):
                raise RetirementOperationConflict('Raven manifest binding changed')
        return len(jobs)
