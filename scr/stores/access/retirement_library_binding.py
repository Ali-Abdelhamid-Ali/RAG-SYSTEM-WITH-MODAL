"""Apply existing library legacy ownership to one fenced retirement."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data


def bind_retirement_library_legacy(session, *, reference, barrier_token, library_data):
    """Bind current owner's NULL private rows; caller owns rollback and commit."""
    require_library_data(library_data)
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != reference):
        raise RetirementOperationConflict('exclusive retirement barrier is unavailable')
    operation = session.get(IdentityRetirementOperation, reference)
    if operation is None:
        raise RetirementOperationConflict('retirement operation is unavailable')
    binding = (operation.site, operation.owner_user_id, operation.identity_epoch)
    subject = lock_retirement_subject(session, site=binding[0], owner_user_id=binding[1])
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
    if (operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch) != binding
            or operation.state not in {'accepted', 'cleaning', 'library_jobs_completed', 'semantic_swept', 'known_checkpoints_swept'} or subject.active_reference != reference):
        raise RetirementOperationConflict('retirement subject fence unavailable')
    target = RetirementBinding(reference, *binding)
    if not library_data.has_unbound(session, target):
        return 0
    receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
    if receipt is None or receipt.revoked_at is None:
        raise RetirementOperationConflict('committed revocation receipt unavailable')
    count = library_data.bind_unbound(session, target)
    if count and operation.state != 'accepted':
        operation.state = 'cleaning'
    return count
