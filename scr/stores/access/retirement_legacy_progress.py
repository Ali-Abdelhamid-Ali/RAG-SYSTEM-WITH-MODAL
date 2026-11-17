"""Classify remaining legacy evidence without assigning records to an account epoch."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding
from scr.DB.identity_write_guard import lock_retirement_subject


def legacy_evidence_status(session_factory, *, reference, projection):
    """Distinguish observed unbound SQL from unproven historical storage coverage."""
    if not callable(getattr(projection, 'has_unbound', None)):
        raise RetirementOperationConflict('legacy evidence provider unavailable')
    with session_factory.begin() as session:
        operation=session.get(IdentityRetirementOperation,reference)
        if operation is None:
            raise RetirementOperationConflict('retirement operation unavailable')
        subject=lock_retirement_subject(session,site=operation.site,owner_user_id=operation.owner_user_id)
        operation=session.get(IdentityRetirementOperation,reference,with_for_update=True,populate_existing=True)
        if operation is None or subject.active_reference != reference:
            raise RetirementOperationConflict('retirement subject fence unavailable')
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        if projection.has_unbound(session, binding):
            return 'legacy_identity_evidence_pending'
    return 'no_unbound_identity_rows'
