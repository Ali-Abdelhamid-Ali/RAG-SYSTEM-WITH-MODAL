"""Read signed administrator retirement progress without exposing subject data."""
import json
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from scr.shared.retirement_erasure_ports import ErasurePorts
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation, IdentityRetirementSubject
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_raven_manifest import RetirementRavenReceipt
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_legacy_progress import legacy_evidence_status
from scr.stores.access.retirement_completion_contract import retirement_binding_digest
from scr.stores.access.retirement_completion_ready import completed_status, prepare_retirement_readiness
from scr.stores.access.retirement_tenant import tenant_from_app_state

STATUS_PATH = '/v1/admin/retirement-status'
router = APIRouter()


def _read_status(factory, body, worker_barrier=None, tenant_scope=None, *, ports):
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement absence provider unavailable')
    ports.validate()
    with factory() as session:
        terminal = completed_status(session, body)
        if terminal is not None:
            return terminal
        operation = session.get(IdentityRetirementOperation, body['reference'])
        if operation is None or (operation.site, operation.owner_user_id, operation.identity_epoch) != (
                body['site'], body['owner_user_id'], body['identity_epoch']):
            raise RetirementOperationConflict('retirement binding unavailable')
        subject = session.get(IdentityRetirementSubject, {'site':operation.site,'owner_user_id':operation.owner_user_id})
        if subject is None or subject.active_reference != operation.reference:
            raise RetirementOperationConflict('retirement fence unavailable')
        revocation = session.get(RetirementCacheDrain, operation.reference)
        raven = session.get(RetirementRavenReceipt, operation.reference)
        sql = session.get(RetirementSQLReceipt, operation.reference)
        counts = json.loads(sql.counts_json) if sql else {}
        result = {'reference':operation.reference, 'state':operation.state,
                'revocation_recorded':bool(revocation and revocation.revoked_at),
                'known_raven_receipt_recorded':bool(raven), 'sql_receipt_recorded':bool(sql),
                'known_mobile_job_images':counts.get('known_mobile_image_jobs'),
                'unclassified_job_origin_count':counts.get('unclassified_job_origin_count'),
                'image_proof_scope':counts.get('image_proof_scope'),
                'historical_storage_scope':'unassessed', 'account_deletion_complete':False,
                'data_erasure_ready':False}
    result['legacy_identity_pending'] = legacy_evidence_status(factory, reference=body['reference'], projection=ports.legacy_evidence) == 'legacy_identity_evidence_pending'
    if result['state'] == 'sql_pass_completed' and worker_barrier is not None:
        ready = prepare_retirement_readiness(factory, body, worker_barrier=worker_barrier, tenant_scope=tenant_scope, ports=ports)
        result.update(ready)
        if ready.get('data_erasure_ready') is True:
            result['historical_storage_scope'] = 'configured_application_sources'
    return result


@router.post(STATUS_PATH, tags=['admin-identity'], operation_id='read_retirement_status')
async def retirement_status(request: Request):
    state=request.app.state
    site=getattr(getattr(state,'raven_chat_settings',None),'site',None)
    factory=getattr(state,'raven_chat_session_factory',None)
    if not isinstance(site,str) or not site or not callable(factory):
        raise HTTPException(status_code=503,detail='retirement_status_unavailable')
    if getattr(getattr(state,'raven_service_auth_settings',None),'mode',None) != 'signed':
        raise HTTPException(status_code=503,detail='signed_service_auth_required')
    await require_service_request(request,purpose=ServicePurpose.ADMIN,expected_site=site,
                                  legacy_token=None,require_owner_channel=False)
    try:
        body=await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400,detail='invalid_retirement_status') from error
    fields={'site','owner_user_id','identity_epoch','reference'}
    if (not isinstance(body,dict) or set(body) != fields or any(not isinstance(body[k],str) or not body[k] for k in fields)
            or body['site'] != site):
        raise HTTPException(status_code=400,detail='invalid_retirement_status')
    try:
        retirement_binding_digest(**body)
    except ValueError as error:
        raise HTTPException(status_code=400,detail='invalid_retirement_status') from error
    try:
        ports = getattr(state, 'retirement_erasure_ports', None)
        tenant = tenant_from_app_state(state, site)
        return await run_in_threadpool(_read_status, factory, body,
            getattr(state, 'retirement_http_barrier', None), tenant, ports=ports)
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409,detail='retirement_status_conflict') from error
    except Exception as error:
        raise HTTPException(status_code=503,detail='retirement_status_unavailable') from error


def install_retirement_status_route(app):
    from scr.stores.access.retirement_completion_route import install_retirement_completion_route
    app.include_router(router)
    install_retirement_completion_route(app)
