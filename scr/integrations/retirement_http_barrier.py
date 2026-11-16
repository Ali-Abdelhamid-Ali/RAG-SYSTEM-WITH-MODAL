"""Hold identity leases through the complete ASGI response and background work."""
import os
import re
from functools import partial
import anyio
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier
from scr.shared.retirement_http_admission import (HttpIdentityUnavailable, retirement_http_enabled, acquire_http_identity)

_SCOPE_KEY = 'retirement_http_leases'
_EPOCH = re.compile(r'\A[0-9a-f]{64}\Z')



def configure_retirement_http(app, session_factory):
    """Install admission while retaining the configured fail-closed marker."""
    root = os.getenv('RAVEN_LIBRARY_ORIGINAL_ROOT', '').strip()
    app.state.retirement_http_configured = bool(root)
    app.state.retirement_http_barrier = RetirementWorkerBarrier(root, session_factory) if root else None
    app.state.retirement_http_admission = RetirementHttpAdmission() if root else None


class RetirementHttpBarrierMiddleware:
    def __init__(self, app): self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or _SCOPE_KEY in scope:
            await self.app(scope, receive, send)
            return
        scope[_SCOPE_KEY] = []
        try:
            errors = []

            async def run_app():
                try:
                    await self.app(scope, receive, send)
                except BaseException as error:
                    errors.append(error)

            async with anyio.create_task_group() as group:
                group.start_soon(run_app)
            if errors:
                raise errors[0]
        finally:
            for token in reversed(scope.pop(_SCOPE_KEY)):
                token.close()


async def _acquire_http_identity(scope, *, owner, epoch):
    """Acquire after authentication and before any private access or side effect."""
    if _SCOPE_KEY not in scope or not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
        raise HttpIdentityUnavailable('identity admission is unavailable')
    app = scope.get('app')
    settings = getattr(getattr(app, 'state', None), 'raven_chat_settings', None)
    site = getattr(settings, 'site', None)
    factory = getattr(getattr(app, 'state', None), 'raven_chat_session_factory', None)
    try:
        barrier = getattr(app.state, 'retirement_http_barrier', None)
        if barrier is None or not callable(factory):
            raise HttpIdentityUnavailable('identity admission is unavailable')
        token = await anyio.to_thread.run_sync(partial(barrier.acquire_worker, site=site, owner_user_id=owner, identity_epoch=epoch))
    except Exception as error:
        raise HttpIdentityUnavailable('identity admission is unavailable') from error
    if token is None:
        raise HttpIdentityUnavailable('identity retirement is active')
    scope[_SCOPE_KEY].append(token)
    scope.setdefault("state", {})["retirement_identity_epoch"] = epoch


class RetirementHttpAdmission:
    async def acquire(self, scope, *, owner, epoch):
        await _acquire_http_identity(scope, owner=owner, epoch=epoch)
