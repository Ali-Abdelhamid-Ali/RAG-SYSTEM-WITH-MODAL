"""Bearer-check state every API process shares (capacity review 2026-11-09, B3; ``raven``).

``BearerIdentityVerifier`` keeps three pieces of state: the positive verdict
cache (token hash -> principal), the negative one (token hash -> refused) and
the failed-check budget per client address.  In process memory each API
worker keeps its own, so N workers ask Frappe up to N times per token and an
address may fail N times its budget before every worker refuses it.  Scaling
the API out (needed for a 3500-question burst) therefore needs them shared.

``ASSISTANT_MOBILE_AUTH_STATE``:

* ``memory`` (default): the earlier per-process state;
* ``redis``: the chat Redis (``RAVEN_CHAT_REDIS_URL``) holds all three, each
  key with its TTL, so every worker sees one verdict and one budget.

Redis is an accelerator, never an authority: a Redis error reads as a cache
miss (the token is checked with Frappe again) and as "not throttled", and a
failed write is skipped.  Keys carry only the token's SHA-256 (never the
token) or the client address, plus the channel, so a mobile and a web
verdict never mix.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from scr.integrations.assistant_mobile.failed_auth_limit import FailedAuthLimiter, InProcessFailedAuthLimiter
from scr.shared.student_principal import StudentPrincipal

__all__ = [
    "BearerAuthState",
    "RedisFailedAuthLimiter",
    "RedisNegativeVerdicts",
    "RedisPrincipalVerdicts",
    "SharedAuthStateSettings",
    "bearer_auth_state",
]

AuthStateStore = Literal["memory", "redis"]
_STORES: tuple[AuthStateStore, ...] = ("memory", "redis")
_PREFIX = "rag:bearer-auth:"
_WINDOW_SECONDS = 60
_REDIS_TIMEOUT_SECONDS = 1
LOGGER = logging.getLogger("rag.assistant.mobile")


@dataclass(frozen=True, slots=True)
class SharedAuthStateSettings:
    store: AuthStateStore = "memory"

    def __post_init__(self) -> None:
        if self.store not in _STORES:
            raise RuntimeError(f"ASSISTANT_MOBILE_AUTH_STATE must be one of {', '.join(_STORES)}")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "SharedAuthStateSettings":
        return cls(store=(environ.get("ASSISTANT_MOBILE_AUTH_STATE") or "memory").strip())  # type: ignore[arg-type]


def _redis_client(redis_url: str) -> Any:
    import redis

    return redis.Redis.from_url(
        redis_url, decode_responses=False,
        socket_connect_timeout=_REDIS_TIMEOUT_SECONDS, socket_timeout=_REDIS_TIMEOUT_SECONDS,
    )


def _skipped(operation: str) -> None:
    LOGGER.warning("bearer_auth_state_unavailable operation=%s", operation)


class RedisPrincipalVerdicts:
    """Token hash -> ``StudentPrincipal`` with a TTL (the verifier's positive cache)."""

    def __init__(self, client: Any, *, channel: str, clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._clock = clock
        self._prefix = f"{_PREFIX}ok:{channel}:"

    def get(self, key: str) -> StudentPrincipal | None:
        try:
            raw = self._client.get(self._prefix + key)
        except Exception:  # noqa: BLE001 - a miss: Frappe checks the token again
            _skipped("get_principal")
            return None
        if raw is None:
            return None
        try:
            fields = json.loads(raw)
            deadline = fields.get("cache_valid_until")
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline) or not self._clock() < deadline:
                return None
            expires = fields.get("expires_at")
            return StudentPrincipal(
                sub=fields["sub"], role=fields["role"], channel=fields["channel"], client_id=fields["client_id"],
                expires_at=datetime.fromisoformat(expires) if expires is not None else None, identity_epoch=fields.get("identity_epoch"),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def put(self, key: str, value: StudentPrincipal, *, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        # Mint before SET: a delayed Redis command cannot extend authorization.
        deadline = self._clock() + ttl_seconds
        payload = json.dumps({
            "cache_valid_until": deadline, "sub": value.sub, "role": value.role, "channel": value.channel, "client_id": value.client_id,
            "expires_at": value.expires_at.isoformat() if value.expires_at is not None else None, "identity_epoch": value.identity_epoch,
        })
        try:
            self._client.set(self._prefix + key, payload, px=max(int(ttl_seconds * 1000), 1))
        except Exception:  # noqa: BLE001 - not cached: the next request checks again
            _skipped("put_principal")


class RedisNegativeVerdicts:
    """Token hash -> refused, with a TTL (the verifier's negative cache)."""

    def __init__(self, client: Any, *, channel: str) -> None:
        self._client = client
        self._prefix = f"{_PREFIX}no:{channel}:"

    def get(self, key: str) -> bool | None:
        try:
            return True if self._client.exists(self._prefix + key) else None
        except Exception:  # noqa: BLE001
            _skipped("get_refusal")
            return None

    def put(self, key: str, value: bool, *, ttl_seconds: float) -> None:
        if ttl_seconds <= 0 or not value:
            return
        try:
            self._client.set(self._prefix + key, b"1", px=max(int(ttl_seconds * 1000), 1))
        except Exception:  # noqa: BLE001
            _skipped("put_refusal")


class RedisFailedAuthLimiter:
    """``FailedAuthLimiter`` over Redis: ``INCR`` + ``EXPIRE`` per address and one-minute window."""

    def __init__(self, client: Any, *, channel: str, per_minute: int, clock: Callable[[], float] = time.time) -> None:
        if isinstance(per_minute, bool) or not isinstance(per_minute, int) or per_minute < 1:
            raise ValueError("per_minute must be a positive integer")
        self._client = client
        self._prefix = f"{_PREFIX}fail:{channel}:"
        self._limit = per_minute
        self._clock = clock

    def _key(self, client_ip: str) -> str:
        return f"{self._prefix}{client_ip}:{int(self._clock() // _WINDOW_SECONDS)}"

    def throttled(self, client_ip: str) -> bool:
        try:
            raw = self._client.get(self._key(client_ip))
        except Exception:  # noqa: BLE001 - never lock a student out because Redis is down
            _skipped("throttled")
            return False
        try:
            return raw is not None and int(raw) >= self._limit
        except (TypeError, ValueError):
            return False

    def record_failure(self, client_ip: str) -> None:
        key = self._key(client_ip)
        try:
            pipeline = self._client.pipeline()
            pipeline.incr(key)
            pipeline.expire(key, 2 * _WINDOW_SECONDS)
            pipeline.execute()
        except Exception:  # noqa: BLE001
            _skipped("record_failure")


@dataclass(frozen=True)
class BearerAuthState:
    """The verifier's three pieces of state; ``None`` caches mean its own in-process ones."""

    limiter: FailedAuthLimiter
    positive: Any = None
    negative: Any = None


def bearer_auth_state(
    settings: SharedAuthStateSettings, *, channel: str, per_minute: int, redis_url: str,
    client_factory: Callable[[str], Any] = _redis_client,
) -> BearerAuthState:
    """The state for one verifier (composition roots only)."""

    if settings.store == "redis":
        if not redis_url:
            raise RuntimeError("ASSISTANT_MOBILE_AUTH_STATE=redis needs RAVEN_CHAT_REDIS_URL")
        client = client_factory(redis_url)
        return BearerAuthState(
            limiter=RedisFailedAuthLimiter(client, channel=channel, per_minute=per_minute),
            positive=RedisPrincipalVerdicts(client, channel=channel),
            negative=RedisNegativeVerdicts(client, channel=channel),
        )
    return BearerAuthState(limiter=InProcessFailedAuthLimiter(per_minute=per_minute))
