"""Hold identity leases through the complete ASGI response and background work."""
import os
import re
from functools import partial
import anyio
from scr.stores.access.retirement_worker_barrier import RetirementWorkerBarrier

_SCOPE_KEY = 'retirement_http_leases'
_EPOCH = re.compile(r'\A[0-9a-f]{64}\Z')


class HttpIdentityUnavailable(RuntimeError):
    """A request cannot prove its identity or obtain the retirement lease."""


def configure_retirement_http(app, session_factory):
    """Expose the existing originals-volume capability only when configured."""
    root = os.getenv('RAVEN_LIBRARY_ORIGINAL_ROOT', '').strip()
    app.state.retirement_http_barrier = RetirementWorkerBarrier(root, session_factory) if root else None


def retirement_http_enabled(scope):
    return getattr(getattr(scope.get('app'), 'state', None), 'retirement_http_barrier', None) is not None


class RetirementHttpBarrierMiddleware:
    def __init__(self, app): self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or _SCOPE_KEY in scope:
            await self.app(scope, receive, send)
            return
        scope[_SCOPE_KEY] = []
        try:
            await self.app(scope, receive, send)
        finally:
            for token in reversed(scope.pop(_SCOPE_KEY)):
                token.close()


async def acquire_http_identity(scope, *, owner, epoch):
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
