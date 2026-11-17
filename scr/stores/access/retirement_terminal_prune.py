"""Prune one verified retirement's raw ledgers inside the caller transaction."""
import json
import re
from sqlalchemy import delete, select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
    RetirementTraceReceipt, RetirementTraceScopeReceipt)
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import ErasurePorts, RetirementBinding
from scr.stores.access.retirement_tenant import RetirementTenantScope
from scr.stores.access.retirement_image_coverage import checked_image_counts

_LEDGERS = (RetirementRavenManifest, RetirementRavenReceipt, RetirementCacheDrain,
    RetirementCheckpointReceipt, RetirementSemanticReceipt, RetirementTraceInventory,
    RetirementTraceProviderInventory, RetirementTraceReceipt, RetirementTraceScopeReceipt)
_COUNTS = frozenset(('unclassified_job_origin_count', 'unclassified_image_keys_checked', 'known_mobile_image_jobs', 'known_mobile_image_keys',
    'browser_access', 'browser_refresh', 'browser_families', 'browser_identities', 'approved_facts',
    'memory_states', 'retrieval_results', 'message_feedback', 'mobile_turns', 'jobs',
    'private_resources', 'checkpoint_ownership', 'upload_reservations', 'image_reservations'))


def _require_safe_counts(receipt):
    try:
        counts = json.loads(receipt.counts_json)
        if not isinstance(counts, dict): raise ValueError
        for key, value in counts.items():
            if key in _COUNTS and type(value) is int and value >= 0: continue
            if key == 'image_proof_scope' and value == 'known_current_jobs_only': continue
            if key in ('known_mobile_image_root_fingerprint', 'unclassified_image_root_fingerprint') and isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value): continue
            raise ValueError
    except (TypeError, ValueError):
        raise RetirementOperationConflict('retirement SQL receipt is not anonymous') from None


def prune_terminal_retirement(session, operation, *, retained_alias, tenant_scope, ports):
    """Caller verifies College confirmation, readiness, exclusive lock, and commits.

    Tenant scope comes from trusted deployment configuration; operation and subject
    must already be locked. No commit, external I/O, or completion claim occurs here.
    """
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement remap provider unavailable')
    ports.validate()
    if not isinstance(tenant_scope, RetirementTenantScope) or tenant_scope.site != operation.site:
        raise RetirementOperationConflict('retirement tenant binding unavailable')
    reference, site, owner = operation.reference, operation.site, operation.owner_user_id
    subject = session.get(IdentityRetirementSubject, (site, owner), with_for_update=True)
    if subject is None or (subject.site, subject.owner_user_id, subject.active_reference) != (site, owner, reference):
        raise RetirementOperationConflict('retirement subject binding changed')
    receipt = session.get(RetirementSQLReceipt, reference, with_for_update=True)
    if receipt is None or receipt.reference != reference:
        raise RetirementOperationConflict('retirement SQL receipt unavailable')
    _require_safe_counts(receipt)
    checked_image_counts(receipt)
    # Case-insensitive SQL collations must not broaden the reference scope.
    for model in _LEDGERS:
        references = session.scalars(select(model.reference).where(model.reference == reference).with_for_update())
        if any(value != reference for value in references):
            raise RetirementOperationConflict('retirement ledger reference mismatch')
    binding = RetirementBinding(reference=reference, site=site, owner_user_id=owner,
                                identity_epoch=operation.identity_epoch)
    ports.library_remap.clear_approvals(session, binding, configured_site=tenant_scope.site)
    ports.library_remap.remap_creators(session, binding, configured_site=tenant_scope.site, retained_alias=retained_alias)
    ports.conversation_remap.remap_foreign_approver(session, binding, retained_alias=retained_alias)
    for model in _LEDGERS:
        session.execute(delete(model).where(model.reference == reference))
    session.delete(operation)
    session.delete(subject)
    session.flush()
