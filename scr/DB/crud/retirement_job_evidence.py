"""Answering-owned, transaction-scoped epoch attribution for evidence keys."""
from sqlalchemy import select
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_evidence import EvidenceKey

_BATCH = 200


def matching_job_epoch(session, key: EvidenceKey, *, epoch: str) -> bool:
    if (not isinstance(key, EvidenceKey) or key.kind not in ('question', 'reply')
            or not all(isinstance(v, str) and v for v in (key.owner_user_id, key.site, key.channel_id, key.message_id))
            or (key.kind == 'question' and key.source_revision is None)):
        raise RetirementOperationConflict('answer evidence provenance requires reconciliation')
    criteria = [RagChatJob.owner_user_id == key.owner_user_id, RagChatJob.site == key.site,
                RagChatJob.channel_id == key.channel_id, RagChatJob.kind == 'answer']
    if key.kind == 'question':
        criteria += [RagChatJob.question_message_id == key.message_id, RagChatJob.source_revision == key.source_revision]
    else:
        criteria += [RagChatJob.raven_reply_message_id == key.message_id]
    cursor, epochs = None, set()
    while True:
        query = select(RagChatJob).where(*criteria).order_by(RagChatJob.id).limit(_BATCH).with_for_update()
        if cursor is not None: query = query.where(RagChatJob.id > cursor)
        jobs = list(session.scalars(query))
        if not jobs: break
        for job in jobs:
            actual = (job.owner_user_id, job.site, job.channel_id,
                      job.question_message_id if key.kind == 'question' else job.raven_reply_message_id)
            if actual != (key.owner_user_id, key.site, key.channel_id, key.message_id) or not job.owner_identity_epoch:
                raise RetirementOperationConflict('answer evidence job attribution requires reconciliation')
            epochs.add(job.owner_identity_epoch)
        cursor = jobs[-1].id
    if not epochs or (epoch in epochs and len(epochs) != 1):
        raise RetirementOperationConflict('answer evidence job attribution requires reconciliation')
    return epoch in epochs
