"""Purpose-isolated wake/readiness route: no prompt parsing or permit access."""
import asyncio
import json
import os
import stat
import time
from pathlib import Path

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Histogram

from scr.gpu_modal.schedule.state import closed_hours

from . import telemetry, wake_auth
from .service_auth import _bounded_raw_body, _unique_headers

WAKE = Counter('gateway_wake_total', 'Metadata-only wake outcomes', ('outcome',))
PROBE = Histogram('gateway_wake_readiness_seconds', 'Authenticated readiness HTTP time')

# One Lua transaction bounds all gateway replicas. Duplicate signed intents
# are harmless and return cached metadata, never another upstream request.
RESERVE = """
local old = redis.call('GET', KEYS[1])
if old then
  if old == '-1' then return -1 end
  return 0
end
redis.call('SET', KEYS[1], '1', 'EX', 120)
local n = redis.call('INCR', KEYS[2])
if n == 1 then redis.call('EXPIRE', KEYS[2], 60) end
if n > 60 then
  redis.call('SET', KEYS[1], '-1', 'EX', 120)
  return -1
end
if not redis.call('SET', KEYS[3], '1', 'NX', 'EX', 5) then return 0 end
return 1
"""


def keyring():
    path = Path(os.environ['GATEWAY_WAKE_KEYRING_FILE'])
    if not path.is_absolute():
        raise ValueError('wake_key_invalid')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 65536:
            raise ValueError('wake_key_invalid')
        with os.fdopen(fd, closefd=False) as stream:
            return json.load(stream)
    finally:
        os.close(fd)


class WakeStore:
    def __init__(self, redis):
        self.redis = redis

    async def reserve(self, site, nonce):
        root = 'assistant-wake:' + site + ':'
        return await self.redis.eval(RESERVE, 3, root + nonce, root + 'rate', root + 'probe')


async def route(request: Request):
    settings = request.app.state.settings
    if not settings.wake_enabled or settings.generation_mode != 'strict' or closed_hours():
        raise HTTPException(503, 'wake_disabled')

    try:
        values = _unique_headers(request.scope['headers'])
        # Signature covers exactly one fixed target and exact empty JSON body.
        if (request.scope.get('raw_path') != wake_auth.PATH.encode() or request.scope.get('query_string')
                or await _bounded_raw_body(request, 2) != b'{}'):
            raise ValueError('wake_auth_invalid')
        nonce = wake_auth.verify(keyring(), values, site=settings.service_auth_site, now=int(time.time()))
    except (ValueError, KeyError, TypeError):
        WAKE.labels('auth_refused').inc()
        raise HTTPException(401, 'wake_auth_invalid') from None
    except OSError:
        raise HTTPException(503, 'wake_auth_unavailable') from None
    store = getattr(request.app.state, 'wake_store', None)
    if store is None:
        # Reuse the production replay Redis after startup verified its durable
        # noeviction policy. Bearer/dev mode is never sufficient for wake.
        auth = request.app.state.service_auth_settings
        if auth is None:
            raise HTTPException(503, 'wake_store_unavailable')
        from redis.asyncio import Redis  # noqa: PLC0415 -- production durable store
        redis = Redis.from_url(auth.replay_redis_url, socket_timeout=2, socket_connect_timeout=2)
        try:
            reserved = await WakeStore(redis).reserve(settings.service_auth_site, nonce)
        except Exception:  # noqa: BLE001 -- durable admission fails closed
            raise HTTPException(503, 'wake_store_unavailable') from None
        finally:
            await redis.aclose()
    else:
        reserved = await store.reserve(settings.service_auth_site, nonce)
    if reserved < 0:
        WAKE.labels('rate_refused').inc()
        raise HTTPException(429, 'wake_capacity_unavailable')
    if reserved == 0:
        WAKE.labels('coalesced').inc()
        status = getattr(request.app.state, 'wake_status', 'warming')
        if time.monotonic() >= getattr(request.app.state, 'wake_cached_until', 0):
            status = 'warming'
        return _reply(status)
    # Same pinned URL/proxy authentication as generation. No student IDs or
    # caller-selected URL/headers reach Modal. One bounded GET, no heartbeat.
    request.state.api_key_id = values['x-wake-key']
    request.app.state.wake_allocate(request)
    started = time.perf_counter()
    telemetry.EXPLICIT_PROBES.inc()
    try:
        async with asyncio.timeout(5):
            async with request.app.state.http.stream('GET', settings.medmo_url + settings.medmo_readiness_path,
                    headers=request.app.state.wake_upstream_headers(settings, request.state.request_id),
                    timeout=httpx.Timeout(5, connect=2)) as response:
                status = 'ready' if response.status_code == 200 else 'warming' if response.status_code == 503 else 'capacity_unavailable'
    except (httpx.HTTPError, asyncio.TimeoutError):
        status = 'capacity_unavailable'
    PROBE.observe(time.perf_counter() - started)
    WAKE.labels(status).inc()
    request.app.state.wake_status = status
    request.app.state.wake_cached_until = time.monotonic() + 5
    return _reply(status)


def _reply(status):
    return JSONResponse({'status': status}, status_code={'ready': 200, 'warming': 202, 'capacity_unavailable': 429}[status],
                        headers={'Cache-Control': 'no-store'})
