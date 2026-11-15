"""Commit terminal provenance before retryable filesystem cleanup and completion."""
from hashlib import sha256

from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.DB.models.base import utc_now
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_completion import RetirementCompletion
from scr.stores.access.retirement_completion_contract import CompletionCommand, canonical_bytes, retirement_binding_digest
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_ready_proofs import readiness_proofs
from scr.stores.access.retirement_terminal_prune import prune_terminal_retirement
from scr.stores.access.retirement_trace_artifacts import remove_accepted_trace_artifacts
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.trace_attempt_ledger import TraceAttemptLedger


def _bound_row(session, command, *, lock=False):
    row = session.get(RetirementCompletion, command.reference, with_for_update=lock, populate_existing=lock)
    if row is None or (row.reference, row.site, row.ready_digest) != (
            command.reference, command.site, command.ready_digest):
        raise RetirementOperationConflict('terminal readiness binding unavailable')
    return row


def _require_replay(row, command, request_body):
    if (row.college_completion_digest, row.request_sha256) != (
            command.college_completion_digest, sha256(request_body).hexdigest()):
        raise RetirementOperationConflict('terminal confirmation binding changed')


def prepare_terminal_locked(factory, command, *, request_body, barrier_token, tenant_scope, ports):
    """The signed College command attests its committed disabled alias and purge."""
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    if (not isinstance(command, CompletionCommand) or not isinstance(request_body, bytes)
            or not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != command.reference):
        raise RetirementOperationConflict('terminal exclusive barrier unavailable')
    with factory.begin() as session:
        # Read the scope without a row lock first: all writers lock subject before
        # operation/completion. Never reverse that order while waiting on workers.
        operation = session.get(IdentityRetirementOperation, command.reference)
        if operation is None:
            row = _bound_row(session, command, lock=True)
            if row.state not in ('finalizing', 'complete'):
                raise RetirementOperationConflict('terminal operation unavailable')
            _require_replay(row, command, request_body)
            return
        subject = session.get(IdentityRetirementSubject,
            (operation.site, operation.owner_user_id), with_for_update=True)
        operation = session.get(IdentityRetirementOperation, command.reference,
            with_for_update=True, populate_existing=True)
        row = _bound_row(session, command, lock=True)
        if (operation is None or subject is None or subject.active_reference != command.reference
                or operation.site != command.site or row.state != 'ready'):
            raise RetirementOperationConflict('terminal operation binding changed')
        body = dict(reference=operation.reference, site=operation.site,
            owner_user_id=operation.owner_user_id, identity_epoch=operation.identity_epoch)
        proofs = readiness_proofs(session, operation, barrier_token=barrier_token, tenant_scope=tenant_scope, ports=ports)
        if (row.binding_sha256 != retirement_binding_digest(**body)
                or row.proofs_sha256 != sha256(canonical_bytes(proofs)).hexdigest()):
            raise RetirementOperationConflict('terminal readiness evidence changed')
        scope = TraceAttemptLedger.subject_digest(site=operation.site,
            owner=operation.owner_user_id, epoch=operation.identity_epoch)
        prune_terminal_retirement(session, operation,
            retained_alias=command.retained_user_name, tenant_scope=tenant_scope, ports=ports)
        row.state = 'finalizing'
        row.trace_scope_digest = scope
        row.college_completion_digest = command.college_completion_digest
        row.request_sha256 = sha256(request_body).hexdigest()
        session.flush()


def finish_terminal_artifacts(factory, command, *, request_body, ledger_root):
    """SQL tombstone fences producers; its row lock serializes cleanup retries.

    A crash after unlink rolls back only this final marker. The already committed
    finalizing record retains the opaque scope, so no raw identity is recreated.
    """
    with factory.begin() as session:
        row = _bound_row(session, command, lock=True)
        _require_replay(row, command, request_body)
        if row.state == 'complete':
            return command.response(request_body=request_body)
        if row.state != 'finalizing':
            raise RetirementOperationConflict('terminal preparation is incomplete')
        result = remove_accepted_trace_artifacts(TraceAttemptLedger(ledger_root), row.trace_scope_digest)
        if not result['complete']:
            return dict(reference=command.reference, account_deletion_complete=False, state='finalizing')
        row.state, row.trace_scope_digest, row.completed_at = 'complete', None, utc_now()
        session.flush()
        return command.response(request_body=request_body)


def execute_retirement_completion(factory, command, *, request_body, worker_barrier, tenant_scope, ports):
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    with factory() as session:
        phase = _bound_row(session, command).state
    if phase == 'ready':
        try:
            token = worker_barrier.acquire_retirement(reference=command.reference)
        except RetirementOperationConflict:
            # A concurrent terminal request may already have removed the raw
            # operation; only its verified committed tombstone permits replay.
            with factory() as session:
                row = _bound_row(session, command)
                if row.state not in ('finalizing', 'complete'):
                    raise
                _require_replay(row, command, request_body)
        else:
            if token is None:
                return dict(reference=command.reference, state='worker_drain_pending', account_deletion_complete=False)
            try:
                prepare_terminal_locked(factory, command, request_body=request_body,
                    barrier_token=token, tenant_scope=tenant_scope, ports=ports)
            finally:
                token.close()
    return finish_terminal_artifacts(factory, command, request_body=request_body, ledger_root=worker_barrier._root)
