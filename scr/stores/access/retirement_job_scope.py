"""Select only the exact persisted identity, despite SQL collation aliases."""
from sqlalchemy import select
from scr.DB.models.rag_chat_job import RagChatJob


def current_retirement_jobs(session, operation):
    rows = session.scalars(select(RagChatJob).where(
        RagChatJob.site == operation.site, RagChatJob.owner_user_id == operation.owner_user_id,
        RagChatJob.owner_identity_epoch == operation.identity_epoch).with_for_update())
    return [row for row in rows if (row.site, row.owner_user_id, row.owner_identity_epoch) ==
            (operation.site, operation.owner_user_id, operation.identity_epoch)]
