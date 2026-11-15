"""Install the signed administrator revocation receipt endpoint."""
from fastapi import APIRouter, HTTPException, Request
from scr.stores.access.retirement_revocation_receipt import receive_oauth_revocation

REVOCATION_PATH = '/v1/admin/oauth-revocations'
router = APIRouter()


@router.post(REVOCATION_PATH, tags=['admin-identity'], operation_id='receive_oauth_revocation')
async def receive_revocation(request: Request):
    settings = getattr(request.app.state, 'raven_chat_settings', None)
    site = getattr(settings, 'site', None)
    factory = getattr(request.app.state, 'raven_chat_session_factory', None)
    if not isinstance(site, str) or not site or not callable(factory):
        raise HTTPException(status_code=503, detail='revocation_unavailable')
    return await receive_oauth_revocation(request, session_factory=factory, expected_site=site)


def install_retirement_revocation_route(app):
    app.include_router(router)
