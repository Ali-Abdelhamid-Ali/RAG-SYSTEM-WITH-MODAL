"""Report durable known-reference progress without claiming a complete inventory."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_document, require_raven_removal_receipt


def advance_known_raven_references(session_factory, *, reference, barrier_token, job_data):
    """Persist known job references and wait for their signed removal receipt."""
    stage_raven_job_manifest(session_factory, reference=reference, barrier_token=barrier_token, job_data=job_data)
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None:
            raise RetirementOperationConflict('retirement operation unavailable')
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
        if operation is None or subject.active_reference != reference:
            raise RetirementOperationConflict('retirement subject fence unavailable')
        # Even an empty RAG-job list must wait for College. Its independently
        # inventoried inbox can contain attachments/messages with no RAG job.
        current_raven_manifest_document(session, operation, job_data=job_data)
        if session.get(RetirementRavenReceipt, reference, with_for_update=True) is None:
            return 'raven_ack_pending'
        require_raven_removal_receipt(session, operation, job_data=job_data)
        return 'known_raven_references_removed'
