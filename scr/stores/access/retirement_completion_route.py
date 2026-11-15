"""Signed College confirmation of terminal erasure, without raw identity input."""
import json

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.stores.access.retirement_completion_contract import COMPLETION_PATH, CompletionCommand
from scr.stores.access.retirement_completion_execute import execute_retirement_completion
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_tenant import tenant_from_app_state

router = APIRouter()


@router.post(COMPLETION_PATH, tags=['admin-identity'], operation_id='complete_retirement')
async def retirement_completion(request: Request):
    state = request.app.state
    site = getattr(getattr(state, 'raven_chat_settings', None), 'site', None)
    factory = getattr(state, 'raven_chat_session_factory', None)
    barrier = getattr(state, 'retirement_http_barrier', None)
    if not isinstance(site, str) or not site or not callable(factory) or barrier is None:
        raise HTTPException(status_code=503, detail='retirement_completion_unavailable')
    if getattr(getattr(state, 'raven_service_auth_settings', None), 'mode', None) != 'signed':
        raise HTTPException(status_code=503, detail='signed_service_auth_required')
    await require_service_request(request, purpose=ServicePurpose.ADMIN, expected_site=site,
        legacy_token=None, require_owner_channel=False)
    raw = await request.body()
    try:
        if len(raw) > 4096:
            raise ValueError('terminal command is too large')
        command = CompletionCommand.parse(json.loads(raw), expected_site=site)
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=400, detail='invalid_retirement_completion') from error
    try:
        return await run_in_threadpool(execute_retirement_completion, factory, command,
            request_body=raw, worker_barrier=barrier, tenant_scope=tenant_from_app_state(state, site),
            ports=getattr(state, 'retirement_erasure_ports', None))
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409, detail='retirement_completion_conflict') from error
    except Exception as error:
        raise HTTPException(status_code=503, detail='retirement_completion_unavailable') from error


def install_retirement_completion_route(app):
    app.include_router(router)
