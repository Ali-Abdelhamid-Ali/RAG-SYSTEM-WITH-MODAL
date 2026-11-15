"""Validate retirement admission before selecting or reconciling library work."""
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.retirement_contract import RetirementOperationConflict


def eligible_cleanup_jobs(session, reference, limit, library_data):
    require_library_data(library_data)
    operation = session.get(IdentityRetirementOperation, reference)
    if operation is None:
        raise RetirementOperationConflict('retirement operation is unavailable')
    binding = (operation.site, operation.owner_user_id, operation.identity_epoch)
    subject = session.get(IdentityRetirementSubject, {
        'site': binding[0], 'owner_user_id': binding[1]}, with_for_update=True)
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
    if operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch) != binding:
        raise RetirementOperationConflict('retirement operation binding changed')
    receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
    if (subject is None or subject.active_reference != reference or receipt is None
            or receipt.revoked_at is None or operation.state == 'complete'):
        raise RetirementOperationConflict('revocation evidence or subject fence unavailable')
    target = RetirementBinding(reference, *binding)
    return library_data.eligible_jobs(session, target, limit)

