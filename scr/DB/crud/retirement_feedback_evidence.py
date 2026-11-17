"""Conversation-owned feedback provenance and deletion through a neutral job matcher."""
from scr.DB.crud.retirement_evidence_delete import delete_proven_rows
from scr.DB.models.message_feedback import MessageFeedback
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_evidence import EvidenceKey


def feedback_key(row):
    if row.chat_id is not None or row.message_id is not None:
        raise RetirementOperationConflict('answer evidence provenance requires reconciliation')
    return EvidenceKey(row.raven_owner_user_id, row.raven_site, row.raven_channel_id,
                       row.raven_message_id, 'reply')


def remove_feedback_evidence(session, binding, matches_job):
    model = MessageFeedback
    def belongs(row):
        if (row.raven_owner_user_id, row.raven_site) != (binding.owner_user_id, binding.site):
            raise RetirementOperationConflict('answer evidence scope requires reconciliation')
        return matches_job(session, feedback_key(row), epoch=binding.identity_epoch)
    return delete_proven_rows(session, model,
        (model.raven_owner_user_id == binding.owner_user_id) & (model.raven_site == binding.site), belongs)
