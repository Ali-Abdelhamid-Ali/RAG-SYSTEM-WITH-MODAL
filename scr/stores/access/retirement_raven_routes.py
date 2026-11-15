"""Mount signed known-Raven-reference exchange without claiming account erasure."""
from fastapi import APIRouter, HTTPException, Request
from scr.stores.access.retirement_raven_export import export_raven_manifest
from scr.stores.access.retirement_raven_receiver import receive_raven_removal

MANIFEST_PATH = '/v1/admin/raven-manifest'
RECEIPT_PATH = '/v1/admin/raven-removal-receipts'
router = APIRouter()


def _runtime(request):
    state = request.app.state
    site = getattr(getattr(state, 'raven_chat_settings', None), 'site', None)
    factory = getattr(state, 'raven_chat_session_factory', None)
    barrier = getattr(state, 'retirement_http_barrier', None)
    if not isinstance(site, str) or not site or not callable(factory) or barrier is None:
        raise HTTPException(status_code=503, detail='raven_exchange_unavailable')
    ports = getattr(state, "retirement_erasure_ports", None)
    job_data = getattr(ports, "job_data", None)
    return site, factory, barrier, job_data


@router.post(MANIFEST_PATH, tags=['admin-identity'], operation_id='export_known_raven_manifest')
async def manifest(request: Request):
    site, factory, barrier, job_data = _runtime(request)
    return await export_raven_manifest(request, session_factory=factory, expected_site=site, worker_barrier=barrier, job_data=job_data)


@router.post(RECEIPT_PATH, tags=['admin-identity'], operation_id='receive_known_raven_removal')
async def receipt(request: Request):
    site, factory, _, job_data = _runtime(request)
    return await receive_raven_removal(request, session_factory=factory, expected_site=site, job_data=job_data)


def install_retirement_raven_routes(app):
    app.include_router(router)
