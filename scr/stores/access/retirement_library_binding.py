"""Apply existing library legacy ownership to one fenced retirement."""
from sqlalchemy import select
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.stores.access.retirement_operation import RetirementOperationConflict, lock_retirement_subject
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.library.identity_binding import bind_unbound_private_resources


def bind_retirement_library_legacy(session, *, reference, barrier_token):
    """Bind current owner's NULL private rows; caller owns rollback and commit."""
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
    legacy = session.scalar(select(RagLibraryResource.id).where(
        RagLibraryResource.scope == 'private', RagLibraryResource.owner_user_id == binding[1],
        RagLibraryResource.owner_identity_epoch.is_(None)).limit(1).with_for_update())
    if legacy is None:
        return 0
    receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
    if receipt is None or receipt.revoked_at is None:
        raise RetirementOperationConflict('committed revocation receipt unavailable')
    count = bind_unbound_private_resources(session, owner_user_id=binding[1], identity_epoch=binding[2])
    if count and operation.state != 'accepted':
        operation.state = 'cleaning'
    return count
