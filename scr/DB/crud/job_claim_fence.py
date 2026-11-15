"""Lock an eligible job only after the corresponding retirement subject."""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.access.retirement_operation import RetirementOperationConflict, require_subject_writable


def _not_retiring():
    return ~select(IdentityRetirementSubject.owner_user_id).where(
        IdentityRetirementSubject.site == RagChatJob.site,
        IdentityRetirementSubject.owner_user_id == RagChatJob.owner_user_id,
        IdentityRetirementSubject.active_reference.is_not(None),
    ).exists()


def discover_candidates(session, statement, *, limit: int):
    """Read candidate identities without job locks; subject is rechecked later."""
    return list(session.execute(statement.where(_not_retiring()).with_only_columns(
        RagChatJob.id, RagChatJob.site, RagChatJob.owner_user_id, maintain_column_froms=True
    ).limit(limit)))


def lock_fenced_candidate(session, statement, candidate):
    """Lock subject then recheck the complete job predicate under a job lock."""
    try:
        require_subject_writable(session, site=candidate.site, owner_user_id=candidate.owner_user_id)
    except RetirementOperationConflict as error:
        if error.__cause__ is not None:
            raise  # Caller must roll back/retry an insertion race.
        return None
    return session.scalar(statement.where(RagChatJob.id == candidate.id).with_for_update(
        skip_locked=True).execution_options(populate_existing=True).limit(1))


def claim_fenced_candidate(session, statement):
    candidates = discover_candidates(session, statement, limit=1)
    return None if not candidates else lock_fenced_candidate(session, statement, candidates[0])
