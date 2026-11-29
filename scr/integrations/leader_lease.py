"""One dispatcher replica at a time runs a loop meant to run once (plan 2026-11-11 wave 3.3).

A Redis key holds the current leader's random token for ``ttl_seconds``; the
holder renews it on every check, a replica that is not the holder takes it
only once it has expired.  A Redis error answers "not the leader" for that
check, so a loop is skipped rather than run twice.  The loop it guards must
already be safe to skip (the backlog scale hint is: the durable queue answers
without it).
"""
from __future__ import annotations

from scr.telemetry.redis import ObservedRedis
from scr.observability import SafeStageTimer, operational_stages_enabled

import secrets
from typing import Any

__all__ = ["RedisLeaderLease"]

# Take the key when free, or renew it when we hold it; atomic in Redis.
_ACQUIRE_OR_RENEW = """
local current = redis.call('GET', KEYS[1])
if current == false then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  return 1
end
if current == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
return 0
"""


class RedisLeaderLease:
    def __init__(self, *, client: Any, key: str, ttl_seconds: float) -> None:
        if not key or not 1 <= ttl_seconds <= 600:
            raise ValueError("leader lease key and ttl (1..600 s) are required")
        self._client = ObservedRedis(client, timer_factory=SafeStageTimer.begin, enabled=operational_stages_enabled)
        self._key = key
        self._ttl_ms = int(ttl_seconds * 1000)
        self._token = secrets.token_hex(16)

    async def is_leader(self) -> bool:
        try:
            return bool(await self._client.eval(_ACQUIRE_OR_RENEW, 1, self._key, self._token, self._ttl_ms))
        except Exception:  # noqa: BLE001 - an unreachable Redis means "skip this tick"
            return False

    async def close(self) -> None:
        close = getattr(self._client, "aclose", None)
        if callable(close):
            await close()
