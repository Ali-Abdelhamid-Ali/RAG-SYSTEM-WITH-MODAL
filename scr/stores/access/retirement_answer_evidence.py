"""Remove native answer evidence only when its existing job provenance proves epoch."""
from sqlalchemy import delete, select
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.retrieval_result import RetrievalResult
from scr.stores.access.retirement_operation import RetirementOperationConflict

_BATCH = 200


def _matching_jobs(session, row, *, epoch, retrieval):
    owner, site, channel = row.raven_owner_user_id, row.raven_site, row.raven_channel_id
    message = row.raven_query_message_id if retrieval else row.raven_message_id
    if not all(isinstance(v, str) and v for v in (owner, site, channel, message)):
        raise RetirementOperationConflict("answer evidence provenance requires reconciliation")
    if row.chat_id is not None or (retrieval and (row.query_message_id is not None or row.raven_source_revision is None)) or (not retrieval and row.message_id is not None):
        raise RetirementOperationConflict("answer evidence provenance requires reconciliation")
    criteria = [RagChatJob.owner_user_id == owner, RagChatJob.site == site,
                RagChatJob.channel_id == channel, RagChatJob.kind == 'answer']
    if retrieval:
        criteria += [RagChatJob.question_message_id == message, RagChatJob.source_revision == row.raven_source_revision]
    else:
        criteria += [RagChatJob.raven_reply_message_id == message]
    cursor = None
    epochs = set()
    while True:
        query = select(RagChatJob).where(*criteria).order_by(RagChatJob.id).limit(_BATCH).with_for_update()
        if cursor is not None:
            query = query.where(RagChatJob.id > cursor)
        jobs = list(session.scalars(query))
        if not jobs:
            break
        for job in jobs:
            exact = (job.owner_user_id, job.site, job.channel_id,
                     job.question_message_id if retrieval else job.raven_reply_message_id)
            if exact != (owner, site, channel, message) or not job.owner_identity_epoch:
                raise RetirementOperationConflict("answer evidence job attribution requires reconciliation")
            epochs.add(job.owner_identity_epoch)
        cursor = jobs[-1].id
    if not epochs or (epoch in epochs and len(epochs) != 1):
        raise RetirementOperationConflict("answer evidence job attribution requires reconciliation")
    return epoch in epochs


def remove_attributed_answer_evidence(session, *, owner, site, epoch):
    """Check each candidate against all matching jobs, then delete before jobs.

    Uses bounded batches; all mutations remain in the caller's transaction.
    """
    counts = {}
    for model, label, retrieval in ((RetrievalResult, 'retrieval_results', True),
                                    (MessageFeedback, 'message_feedback', False)):
        count, cursor = 0, None
        while True:
            query = select(model).where(model.raven_owner_user_id == owner, model.raven_site == site).order_by(model.id).limit(_BATCH).with_for_update()
            if cursor is not None:
                query = query.where(model.id > cursor)
            rows = list(session.scalars(query))
            if not rows:
                break
            selected = []
            for row in rows:
                if row.raven_owner_user_id != owner or row.raven_site != site:
                    raise RetirementOperationConflict("answer evidence scope requires reconciliation")
                if _matching_jobs(session, row, epoch=epoch, retrieval=retrieval):
                    selected.append(row.id)
            cursor = rows[-1].id
            if selected:
                count += session.execute(delete(model).where(model.id.in_(selected))).rowcount
        counts[label] = count
    return counts
