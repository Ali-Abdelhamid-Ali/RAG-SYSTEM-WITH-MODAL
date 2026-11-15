"""Validate durable current-project trace inventory and all removal receipts."""
from hashlib import sha256
import json
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)
from scr.stores.access.retirement_operation import RetirementOperationConflict


def require_trace_scope_receipt(session, reference):
    inventory = session.get(RetirementTraceInventory, reference, with_for_update=True)
    provider = session.get(RetirementTraceProviderInventory, reference, with_for_update=True)
    receipt = session.get(RetirementTraceScopeReceipt, reference, with_for_update=True)
    if inventory is None or provider is None or receipt is None:
        raise RetirementOperationConflict('trace cleanup evidence unavailable')
    if (sha256(inventory.snapshot_json.encode()).hexdigest() != inventory.snapshot_sha256
            or sha256(provider.roots_json.encode()).hexdigest() != provider.roots_sha256
            or provider.snapshot_sha256 != inventory.snapshot_sha256
            or (receipt.snapshot_sha256, receipt.project_fingerprint, receipt.roots_sha256) !=
               (inventory.snapshot_sha256, provider.project_fingerprint, provider.roots_sha256)):
        raise RetirementOperationConflict('trace cleanup evidence conflicts')
    roots = json.loads(provider.roots_json)
    if not isinstance(roots, list) or len({row['root_id'] for row in roots}) != len(roots):
        raise RetirementOperationConflict('trace provider inventory invalid')
    for row in roots:
        item = session.get(RetirementTraceReceipt, (reference, row['root_id']), with_for_update=True)
        if (item is None or item.phase != 'removed' or item.snapshot_sha256 != inventory.snapshot_sha256
                or item.project_fingerprint != provider.project_fingerprint
                or sha256(item.plan_json.encode()).hexdigest() != item.plan_sha256):
            raise RetirementOperationConflict('trace root receipt unavailable')
    return receipt


def require_unchanged_trace_attempts(session, reference, operation, barrier_token):
    from scr.trace_attempt_ledger import TraceAttemptLedger
    root = getattr(barrier_token, 'root', None)
    if not isinstance(root, str) or not root:
        raise RetirementOperationConflict('trace barrier root unavailable')
    inventory = session.get(RetirementTraceInventory, reference, with_for_update=True)
    snapshot = json.loads(inventory.snapshot_json)
    ledger = TraceAttemptLedger(root)
    scope = dict(site=operation.site, owner=operation.owner_user_id, epoch=operation.identity_epoch)
    try:
        ledger.require_no_unknown(**scope)
    except ValueError as error:
        raise RetirementOperationConflict('trace attempt requires reconciliation') from error
    if list(ledger.list_subject(**scope)) != snapshot['attempts']:
        raise RetirementOperationConflict('trace attempt inventory changed')
