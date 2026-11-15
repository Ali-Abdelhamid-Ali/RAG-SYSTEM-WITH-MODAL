"""Authenticated Raven reference-removal acknowledgement; no mounted route."""
from hashlib import sha256
import json
from fastapi import HTTPException, Request
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.stores.access.retirement_operation import RetirementOperationConflict, lock_retirement_subject
from scr.stores.access.retirement_raven_digest import SCOPE, current_raven_manifest_digest, require_raven_removal_receipt


async def receive_raven_removal(request: Request, *, session_factory, expected_site: str):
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
    try:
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
            digest = current_raven_manifest_digest(session, operation)
            if body['manifest_digest'] != digest:
                raise RetirementOperationConflict('Raven manifest digest mismatch')
            receipt = session.get(RetirementRavenReceipt, operation.reference, with_for_update=True)
            if receipt is None:
                metadata = {'scope': SCOPE, 'key_id': principal.key_id, 'body_sha256': body_hash}
                session.add(RetirementRavenReceipt(reference=operation.reference, manifest_digest=digest,
                    signed_ack=json.dumps(metadata, sort_keys=True, separators=(',', ':'))))
            else:
                require_raven_removal_receipt(session, operation)
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409, detail='raven_receipt_conflict') from error
    return {'status': 'raven_references_acknowledged', 'reference': body['reference'], 'body_sha256': body_hash}
