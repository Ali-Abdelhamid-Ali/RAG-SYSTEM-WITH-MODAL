"""Retrieval-owned provenance and deletion, using a neutral answering matcher."""
from scr.DB.crud.retirement_evidence_delete import delete_proven_rows
from scr.DB.models.retrieval_result import RetrievalResult
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_evidence import EvidenceKey


def retrieval_key(row):
    if (row.chat_id is not None or row.query_message_id is not None or row.raven_source_revision is None):
        raise RetirementOperationConflict('answer evidence provenance requires reconciliation')
    return EvidenceKey(row.raven_owner_user_id, row.raven_site, row.raven_channel_id,
                       row.raven_query_message_id, 'question', row.raven_source_revision)


def remove_retrieval_evidence(session, binding, matches_job):
    model = RetrievalResult
    def belongs(row):
        if (row.raven_owner_user_id, row.raven_site) != (binding.owner_user_id, binding.site):
            raise RetirementOperationConflict('answer evidence scope requires reconciliation')
        return matches_job(session, retrieval_key(row), epoch=binding.identity_epoch)
    return delete_proven_rows(session, model,
        (model.raven_owner_user_id == binding.owner_user_id) & (model.raven_site == binding.site), belongs)
