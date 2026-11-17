"""Neutral request admission contract; the ASGI adapter owns lease lifetime."""
from typing import Protocol


class HttpIdentityUnavailable(RuntimeError):
    """The protected request cannot obtain an identity lease."""


class HttpAdmissionPort(Protocol):
    async def acquire(self, scope, *, owner: str, epoch: str) -> None: ...


def retirement_http_enabled(scope):
    state = getattr(scope.get('app'), 'state', None)
    configured = getattr(state, 'retirement_http_configured', None)
    return bool(configured) if configured is not None else getattr(state, 'retirement_http_barrier', None) is not None


async def acquire_http_identity(scope, *, owner, epoch):
    state = getattr(scope.get('app'), 'state', None)
    provider = getattr(state, 'retirement_http_admission', None)
    if not callable(getattr(provider, 'acquire', None)):
        raise HttpIdentityUnavailable('identity admission is unavailable')
    await provider.acquire(scope, owner=owner, epoch=epoch)
