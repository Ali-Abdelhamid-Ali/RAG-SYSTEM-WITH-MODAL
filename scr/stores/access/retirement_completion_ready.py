"""Prepare signed readiness only after verified owned-data erasure; not completion."""
from hashlib import sha256
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.DB.models.base import utc_now
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.stores.access.retirement_completion_contract import canonical_bytes, retirement_binding_digest, retired_epoch_digest
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_ready_proofs import readiness_proofs
from scr.stores.access.retirement_worker_barrier import _Lock


def completed_status(session, body, *, lock=False):
    row = session.get(RetirementCompletion, body['reference'], with_for_update=lock, populate_existing=lock)
    if row is None or row.state == 'ready':
        return None
    if row.site != body['site'] or row.binding_sha256 != retirement_binding_digest(**body):
        raise RetirementOperationConflict('retirement completion binding conflicts')
    return dict(reference=row.reference, state=row.state, data_erasure_ready=True,
                ready_digest=row.ready_digest, account_deletion_complete=row.state == 'complete')


def prepare_readiness_locked(factory, body, *, barrier_token, tenant_scope=None, ports):
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    if (not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != body['reference']):
        raise RetirementOperationConflict('exclusive retirement barrier is required')
    with factory.begin() as session:
        terminal = completed_status(session, body)
        if terminal is not None:
            return terminal
        subject = session.get(IdentityRetirementSubject,
            {'site': body['site'], 'owner_user_id': body['owner_user_id']}, with_for_update=True)
        if subject is None:
            terminal = completed_status(session, body, lock=True)
            if terminal is not None:
                return terminal
            raise RetirementOperationConflict('retirement subject binding is unavailable')
        operation = session.get(IdentityRetirementOperation, body['reference'], with_for_update=True, populate_existing=True)
        if (operation is None or subject.active_reference != body['reference']
                or (operation.site, operation.owner_user_id, operation.identity_epoch) !=
                   (body['site'], body['owner_user_id'], body['identity_epoch'])):
            raise RetirementOperationConflict('retirement subject binding conflicts')
        proofs = readiness_proofs(session, operation, barrier_token=barrier_token, tenant_scope=tenant_scope, ports=ports)
        binding = retirement_binding_digest(**body)
        proofs_hash = sha256(canonical_bytes(proofs)).hexdigest()
        ready = sha256(canonical_bytes(['retirement-ready-v1', binding, proofs_hash])).hexdigest()
        row = session.get(RetirementCompletion, operation.reference, with_for_update=True)
        if row is not None:
            if (row.site, row.binding_sha256, row.proofs_sha256, row.ready_digest, row.state) != (
                    operation.site, binding, proofs_hash, ready, 'ready'):
                raise RetirementOperationConflict('retirement readiness evidence changed')
        else:
            session.add(RetirementCompletion(reference=operation.reference, site=operation.site,
                epoch_digest=retired_epoch_digest(operation.site, operation.identity_epoch), binding_sha256=binding,
                proofs_sha256=proofs_hash, ready_digest=ready, state='ready', ready_at=utc_now()))
        return dict(reference=operation.reference, state='sql_pass_completed',
                    data_erasure_ready=True, ready_digest=ready, account_deletion_complete=False)


def prepare_retirement_readiness(factory, body, *, worker_barrier, tenant_scope=None, ports):
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    retirement_binding_digest(**body)
    with factory.begin() as session:
        terminal = completed_status(session, body)
        if terminal is not None:
            return terminal
    token = worker_barrier.acquire_retirement(reference=body['reference'])
    if token is None:
        return dict(reference=body['reference'], data_erasure_ready=False,
                    state='worker_drain_pending', account_deletion_complete=False)
    try:
        return prepare_readiness_locked(factory, body, barrier_token=token, tenant_scope=tenant_scope, ports=ports)
    finally:
        token.close()
