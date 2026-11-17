"""Coordinate transaction-scoped absence proofs without deleting content."""
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import ErasurePorts, RetirementBinding


def require_owned_content_absent(session, operation, *, tenant_scope=None, ports):
    """All providers are checked before any provider runs; caller owns transaction."""
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    binding = RetirementBinding(reference=operation.reference, site=operation.site,
        owner_user_id=operation.owner_user_id, identity_epoch=operation.identity_epoch)
    phases = ((ports.answering, 'jobs'), (ports.library, 'resources'), (ports.conversation, 'facts'),
        (ports.library, 'uploads'), (ports.answering, 'images'), (ports.conversation, 'checkpoints'),
        (ports.browser, 'browser'), (ports.answering, 'turns'), (ports.retrieval, 'retrieval'),
        (ports.conversation, 'feedback'))
    for provider, category in phases:
        provider.require_absent(session, binding, tenant_scope=tenant_scope, category=category)
