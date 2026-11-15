"""Compatibility facade for the two slice-owned answer-evidence removers."""
from scr.DB.crud.retirement_feedback_evidence import remove_feedback_evidence
from scr.DB.crud.retirement_job_evidence import matching_job_epoch
from scr.DB.crud.retirement_retrieval_evidence import remove_retrieval_evidence
from scr.shared.retirement_erasure_ports import RetirementBinding


def remove_attributed_answer_evidence(session, *, owner, site, epoch):
    """Caller owns the transaction; retrieval precedes feedback as before."""
    binding = RetirementBinding(reference='', site=site, owner_user_id=owner, identity_epoch=epoch)
    return {'retrieval_results': remove_retrieval_evidence(session, binding, matching_job_epoch),
            'message_feedback': remove_feedback_evidence(session, binding, matching_job_epoch)}
