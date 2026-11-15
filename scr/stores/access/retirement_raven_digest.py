"""Canonical durable Raven job manifest and receipt validation."""
from hashlib import sha256
import json
import re
from uuid import UUID
from sqlalchemy import select
from scr.shared.retirement_erasure_ports import RetirementBinding, require_job_data
from scr.DB.models.retirement_raven_manifest import RetirementRavenManifest, RetirementRavenReceipt
from scr.shared.retirement_contract import RetirementOperationConflict

SCOPE = 'known_physical_or_unclassified_references_removed'
_HEX = re.compile(r'\A[0-9a-f]{64}\Z')


def current_raven_manifest_document(session, operation, *, job_data):
    """Check exact job coverage and return the canonical manifest document."""
    require_job_data(job_data)
    binding = RetirementBinding(operation.reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    jobs = job_data.current_jobs(session, binding)
    rows = list(session.scalars(select(RetirementRavenManifest).where(
        RetirementRavenManifest.reference == operation.reference).with_for_update()))
    indexed = {row.job_id: row for row in rows}
    if set(indexed) != {str(job.id) for job in jobs}:
        raise RetirementOperationConflict('Raven job manifest is incomplete')
    items = []
    for job in jobs:
        row = indexed[str(job.id)]
        if (row.site, row.owner_user_id, row.identity_epoch, row.channel_id,
            row.question_message_id, row.raven_reply_message_id) != (
            operation.site, operation.owner_user_id, operation.identity_epoch, job.channel_id,
            job.question_message_id, job.raven_reply_message_id):
            raise RetirementOperationConflict('Raven job manifest binding changed')
        if row.source_kind != job_data.origin(session, job):
            raise RetirementOperationConflict('Raven source classification changed')
        if row.source_kind == 'mobile_verified':
            continue
        items.append({'job_id': row.job_id, 'channel_id': row.channel_id,
                      'question_message_id': row.question_message_id,
                      'raven_reply_message_id': row.raven_reply_message_id, 'source_kind': row.source_kind})
    document = {'version': 2, 'reference': operation.reference,
                'items': sorted(items, key=lambda item: item['job_id'])}
    return document


def raven_manifest_digest(document):
    return sha256(json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def current_raven_manifest_digest(session, operation, *, job_data):
    return raven_manifest_digest(current_raven_manifest_document(session, operation, job_data=job_data))


def require_raven_removal_receipt(session, operation, *, job_data):
    """Validate persisted authenticated scope and still-current exact manifest.

    SQL is trusted; this is not later cryptographic re-verification of an expired
    HTTP signature. A receipt is not evidence of an exhaustive Raven inventory.
    """
    receipt = session.get(RetirementRavenReceipt, operation.reference, with_for_update=True)
    if receipt is None:
        raise RetirementOperationConflict('Raven removal acknowledgement required')
    validate_raven_receipt_metadata(receipt)
    if receipt.manifest_digest != current_raven_manifest_digest(session, operation, job_data=job_data):
        raise RetirementOperationConflict('Raven receipt does not match current manifest')
    return receipt.manifest_digest


def validate_raven_receipt_metadata(receipt):
    """Validate immutable attestation metadata without requiring live job rows."""
    if receipt is None:
        raise RetirementOperationConflict('Raven removal acknowledgement required')
    try:
        metadata = json.loads(receipt.signed_ack)
    except (TypeError, ValueError) as error:
        raise RetirementOperationConflict('Raven receipt metadata invalid') from error
    if (not isinstance(metadata, dict) or set(metadata) != {'scope', 'key_id', 'body_sha256'}
            or metadata['scope'] != SCOPE or not isinstance(metadata['key_id'], str) or not metadata['key_id']
            or not isinstance(metadata['body_sha256'], str) or not _HEX.fullmatch(metadata['body_sha256'])
            or not isinstance(receipt.manifest_digest, str) or not _HEX.fullmatch(receipt.manifest_digest)):
        raise RetirementOperationConflict('Raven receipt metadata invalid')
    return metadata


def persisted_raven_manifest_digest(session, operation):
    """Reconstruct the already-sealed manifest after its job rows were erased."""
    if operation.state != 'sql_pass_completed':
        raise RetirementOperationConflict('Raven post-SQL proof is unavailable')
    rows = session.scalars(select(RetirementRavenManifest).where(
        RetirementRavenManifest.reference == operation.reference).with_for_update())
    items = []
    for row in rows:
        if ((row.site, row.owner_user_id, row.identity_epoch) !=
                (operation.site, operation.owner_user_id, operation.identity_epoch)
                or row.source_kind not in ('mobile_verified', 'unclassified')
                or not row.channel_id or not row.question_message_id):
            raise RetirementOperationConflict('Raven persisted manifest binding conflicts')
        try:
            if str(UUID(row.job_id)) != row.job_id: raise ValueError
        except (ValueError, TypeError, AttributeError) as error:
            raise RetirementOperationConflict('Raven persisted job identifier is invalid') from error
        if row.source_kind != 'mobile_verified':
            items.append(dict(job_id=row.job_id, channel_id=row.channel_id,
                question_message_id=row.question_message_id, raven_reply_message_id=row.raven_reply_message_id,
                source_kind=row.source_kind))
    document = dict(version=2, reference=operation.reference, items=sorted(items, key=lambda item:item['job_id']))
    return raven_manifest_digest(document)
