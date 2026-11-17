"""Authenticated Raven reference-removal acknowledgement."""
from hashlib import sha256
import json
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import require_job_data
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_raven_digest import (
    SCOPE, current_raven_manifest_digest, require_raven_removal_receipt, validate_raven_receipt_metadata)


async def receive_raven_removal(request: Request, *, session_factory, expected_site: str, job_data):
    """Trust a signed ADMIN attestation after Frappe removes listed references.

    The sender remains responsible for the actual removal. This acknowledges
    only known job references, never all messages in the account's Raven scope.
    """
    settings = getattr(request.app.state, 'raven_service_auth_settings', None)
    if getattr(settings, 'mode', None) != 'signed':
        raise HTTPException(status_code=503, detail='signed_service_auth_required')
    principal = await require_service_request(request, purpose=ServicePurpose.ADMIN, expected_site=expected_site,
                                              legacy_token=None, require_owner_channel=False)
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail='invalid_raven_receipt') from error
    fields = {'site', 'owner_user_id', 'identity_epoch', 'reference', 'scope', 'manifest_digest'}
    if (not isinstance(body, dict) or set(body) != fields or any(not isinstance(body[k], str) for k in fields)
            or body['site'] != expected_site or body['scope'] != SCOPE):
        raise HTTPException(status_code=400, detail='invalid_raven_receipt')
    body_hash = sha256(await request.body()).hexdigest()
    await run_in_threadpool(_record_removal, session_factory, body, principal.key_id, body_hash, job_data)
    return {'status': 'raven_references_acknowledged', 'reference': body['reference'], 'body_sha256': body_hash}


def _record_removal(session_factory, body, key_id, body_hash, job_data):
    """Validate and persist the signed receipt away from the event loop."""
    try:
        require_job_data(job_data)
        with session_factory.begin() as session:
            operation = session.get(IdentityRetirementOperation, body['reference'])
            if operation is None:
                raise RetirementOperationConflict('retirement operation unavailable')
            subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
            operation = session.get(IdentityRetirementOperation, body['reference'], with_for_update=True)
            if ((operation.site, operation.owner_user_id, operation.identity_epoch, operation.reference) !=
                (body['site'], body['owner_user_id'], body['identity_epoch'], body['reference'])
                    or subject.active_reference != operation.reference or operation.state == 'complete'):
                raise RetirementOperationConflict('retirement binding conflict')
            receipt = session.get(RetirementRavenReceipt, operation.reference, with_for_update=True)
            if operation.state == 'sql_pass_completed':
                # Jobs no longer exist; replay only the exact attested bytes.
                # A newly verified ADMIN key for the same site may be rotated.
                metadata = validate_raven_receipt_metadata(receipt)
                if (receipt.manifest_digest != body['manifest_digest']
                        or metadata['body_sha256'] != body_hash):
                    raise RetirementOperationConflict('Raven receipt replay conflicts')
                return
            digest = current_raven_manifest_digest(session, operation, job_data=job_data)
            if body['manifest_digest'] != digest:
                raise RetirementOperationConflict('Raven manifest digest mismatch')
            if receipt is None:
                metadata = {'scope': SCOPE, 'key_id': key_id, 'body_sha256': body_hash}
                session.add(RetirementRavenReceipt(reference=operation.reference, manifest_digest=digest,
                    signed_ack=json.dumps(metadata, sort_keys=True, separators=(',', ':'))))
            else:
                require_raven_removal_receipt(session, operation, job_data=job_data)
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409, detail='raven_receipt_conflict') from error
    except Exception as error:
        raise HTTPException(status_code=503, detail='raven_receipt_unavailable') from error
