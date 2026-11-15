"""Delete only mobile turns bound to a verified job in this account epoch."""
from sqlalchemy import delete, select
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.access.retirement_operation import RetirementOperationConflict


def verified_turn_epoch(session, turn, *, owner, site):
    job = session.get(RagChatJob, turn.job_id, with_for_update=True)
    if (job is None or turn.owner_user_id != owner or turn.site != site
            or (job.owner_user_id, job.site, job.channel_id)
            != (turn.owner_user_id, turn.site, turn.channel_id) or not job.owner_identity_epoch):
        raise RetirementOperationConflict('mobile turn attribution requires reconciliation')
    return job.owner_identity_epoch


def remove_attributed_mobile_turns(session, *, owner: str, site: str, epoch: str) -> int:
    """Require exact turn/job owner, site and channel before removing any row."""
    turns = list(session.scalars(select(MobileAssistantTurn).where(
        MobileAssistantTurn.owner_user_id == owner, MobileAssistantTurn.site == site
    ).with_for_update()))
    ids = []
    for turn in turns:
        if verified_turn_epoch(session, turn, owner=owner, site=site) == epoch:
            ids.append(turn.job_id)
    if not ids:
        return 0
    return session.execute(delete(MobileAssistantTurn).where(MobileAssistantTurn.job_id.in_(ids))).rowcount
