"""Bind readiness to actual SQL, revocation, Raven and provider-cleanup evidence."""
from hashlib import sha256
from datetime import timedelta
from sqlalchemy import select
from scr.DB.models.base import utc_timestamp
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.shared.mobile_cache_policy import MAX_POSITIVE_CACHE_SECONDS
from scr.stores.access.retirement_completion_contract import canonical_bytes
from scr.stores.access.retirement_content_proof import require_owned_content_absent
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_raven_digest import persisted_raven_manifest_digest, validate_raven_receipt_metadata
from scr.stores.access.retirement_trace_evidence import require_trace_scope_receipt, require_unchanged_trace_attempts
from scr.stores.access.retirement_image_coverage import checked_image_counts


def readiness_proofs(session, operation, *, barrier_token, tenant_scope=None, ports):
    if operation.state != 'sql_pass_completed':
        raise RetirementOperationConflict('retirement SQL phase is incomplete')
    reference = operation.reference
    sql = session.get(RetirementSQLReceipt, reference, with_for_update=True)
    drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
    raven = session.get(RetirementRavenReceipt, reference, with_for_update=True)
    if sql is None or drain is None or drain.revoked_at is None:
        raise RetirementOperationConflict('retirement revocation or SQL receipt is unavailable')
    checked_image_counts(sql)
    now = session.scalar(select(utc_timestamp()))
    if (drain.started_at is None or drain.not_before is None or now < drain.not_before
            or drain.not_before < drain.started_at + timedelta(seconds=MAX_POSITIVE_CACHE_SECONDS + 1)):
        raise RetirementOperationConflict('retirement cache drain is incomplete')
    metadata = validate_raven_receipt_metadata(raven)
    if raven.manifest_digest != persisted_raven_manifest_digest(session, operation):
        raise RetirementOperationConflict('retirement Raven proof changed')
    trace = require_trace_scope_receipt(session, reference)
    require_unchanged_trace_attempts(session, reference, operation, barrier_token)
    require_owned_content_absent(session, operation, tenant_scope=tenant_scope, ports=ports)
    return dict(sql=sha256(sql.counts_json.encode()).hexdigest(),
        raven=sha256(canonical_bytes([raven.manifest_digest, metadata])).hexdigest(),
        trace=sha256(canonical_bytes([trace.snapshot_sha256, trace.project_fingerprint, trace.roots_sha256])).hexdigest(),
        revocation=sha256(canonical_bytes([str(drain.revoked_at), str(drain.started_at), str(drain.not_before)])).hexdigest())
