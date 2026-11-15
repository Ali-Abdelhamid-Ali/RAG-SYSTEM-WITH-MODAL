"""Signed, bounded export of known Raven job references."""
from uuid import UUID
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import require_job_data
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_document, raven_manifest_digest


async def export_raven_manifest(request: Request, *, session_factory, expected_site, worker_barrier, job_data):
    """Authenticate before exporting; the manifest covers only known job references."""
    settings = getattr(request.app.state, 'raven_service_auth_settings', None)
    if getattr(settings, 'mode', None) != 'signed':
        raise HTTPException(status_code=503, detail='signed_service_auth_required')
    await require_service_request(request, purpose=ServicePurpose.ADMIN, expected_site=expected_site,
                                  legacy_token=None, require_owner_channel=False)
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail='invalid_raven_manifest_request') from error
    fields = {'site', 'owner_user_id', 'identity_epoch', 'reference', 'limit', 'cursor'}
    if (not isinstance(body, dict) or set(body) != fields or
        any(not isinstance(body[k], str) for k in ('site', 'owner_user_id', 'identity_epoch', 'reference')) or
        body['site'] != expected_site or type(body['limit']) is not int or not 1 <= body['limit'] <= 50):
        raise HTTPException(status_code=400, detail='invalid_raven_manifest_request')
    cursor = body['cursor']
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or str(UUID(cursor)) != cursor:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as error:
            raise HTTPException(status_code=400, detail='invalid_raven_manifest_request') from error
    try:
        result = await run_in_threadpool(_export, session_factory, body, worker_barrier, job_data)
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409, detail='raven_manifest_conflict') from error
    except Exception as error:
        raise HTTPException(status_code=503, detail='raven_manifest_unavailable') from error
    if result is None:
        raise HTTPException(status_code=503, detail='raven_manifest_busy', headers={'Retry-After': '1'})
    return result


def _export(session_factory, body, worker_barrier, job_data):
    require_job_data(job_data)
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, body['reference'])
        if operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch, operation.reference) != (
                body['site'], body['owner_user_id'], body['identity_epoch'], body['reference']):
            raise RetirementOperationConflict('retirement binding conflict')
    token = worker_barrier.acquire_retirement(reference=body['reference'])
    if token is None:
        return None
    try:
        stage_raven_job_manifest(session_factory, reference=body['reference'], barrier_token=token, job_data=job_data)
        with session_factory.begin() as session:
            operation = session.get(IdentityRetirementOperation, body['reference'])
            subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
            operation = session.get(IdentityRetirementOperation, body['reference'], with_for_update=True)
            if (subject.active_reference != operation.reference or operation.state in {'complete', 'sql_pass_completed'}
                    or (operation.site, operation.owner_user_id, operation.identity_epoch, operation.reference) !=
                    (body['site'], body['owner_user_id'], body['identity_epoch'], body['reference'])):
                raise RetirementOperationConflict('retirement binding changed')
            document = current_raven_manifest_document(session, operation, job_data=job_data)
        items = document['items']
        if body['cursor'] is not None and not any(item['job_id'] == body['cursor'] for item in items):
            raise RetirementOperationConflict('Raven manifest cursor is unavailable')
        start = next((i + 1 for i, item in enumerate(items) if item['job_id'] == body['cursor']), 0)
        page = items[start:start + body['limit']]
        next_cursor = page[-1]['job_id'] if start + len(page) < len(items) else None
        return {'version': document['version'], 'reference': document['reference'],
                'manifest_digest': raven_manifest_digest(document), 'scope': 'known_physical_or_unclassified_references',
                'items': page, 'next_cursor': next_cursor}
    finally:
        token.close()
