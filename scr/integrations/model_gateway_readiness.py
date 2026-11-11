"""Ledger-free model-gateway readiness: cold-start tolerance and wake-on-open.

The first real question on the new Modal account (2026-10-11,
``.cache/first-question-20261011/receipt.json``) met a scaled-to-zero app: the
cold start took about 289 seconds, longer than the 90-second retrieval
embedding timeout, so a question arriving cold failed.  Two consumers share
this module:

* the native dispatcher asks :class:`ModelGatewayReadiness` whether the model
  upstream is starting before it begins an answer, and waits in the durable
  answer queue (by rescheduling the job, never by holding a worker, within
  the one deadline of ``answer_queue_wait``) instead of failing; and
* the API's chat-open event asks :class:`ModelGatewayWarmer` to send one
  deduplicated, rate-limited readiness request, so the model warms while the
  student types.

The only request either makes is ``GET <MODEL_GATEWAY_URL>/readyz?probe=upstream``:
no body, no student text, no identity, no credential.  It is not a model call.
It can, however, wake a
scale-to-zero Modal container, which Modal bills by the second -- that is the
purpose, and the reason the warmer is deduplicated per conversation and
globally rate-limited.  ``probe=upstream`` is the gateway's explicit wake path:
a plain ``/readyz`` (what healthchecks may poll) contacts no upstream unless
``GATEWAY_READYZ_PROBE_UPSTREAMS=true``, so without the parameter neither the
wake nor the cold-start wait would ever reach Modal.  The gateway caches its
upstream probe (10 s by default, singleflight per pool) and reports
``unverified`` (HTTP 200) without contacting Modal while its evaluation ledger
is enabled.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
import os
import time
from typing import Callable, Literal

import httpx


LOGGER = logging.getLogger("raven.model_gateway_readiness")

GatewayModelState = Literal["ready", "starting", "unavailable", "unknown"]

READINESS_PATH = "/readyz"
#: The gateway's explicit upstream probe (``scr/gpu_modal/gateway/app.py``);
#: without it ``/readyz`` is shallow and never wakes the model.
READINESS_QUERY = "probe=upstream"
DEFAULT_READINESS_TIMEOUT_SECONDS = 8.0
#: Wave 2.3: the longest a plain ``ready`` may be reused (the gateway itself
#: caches its upstream probe for ``GATEWAY_READYZ_CACHE_SECONDS``, 10 s).
MAX_READY_CACHE_SECONDS = 10.0
READY_CACHE_ENV = "RAVEN_MODEL_READINESS_READY_CACHE_SECONDS"


def ready_cache_seconds_from_environment() -> float:
    """``RAVEN_MODEL_READINESS_READY_CACHE_SECONDS`` (0..10, default 0: always ask)."""

    return _bounded_float(READY_CACHE_ENV, 0.0, minimum=0.0, maximum=MAX_READY_CACHE_SECONDS)
# How long an answer waits for a cold or busy model, and how often it asks
# again, is the durable answer queue's policy (``answer_queue_wait``,
# 2026-11-01), not this client's.
DEFAULT_WAKE_COOLDOWN_SECONDS = 300.0
DEFAULT_WAKE_GLOBAL_INTERVAL_SECONDS = 5.0
MAX_TRACKED_WAKE_CONVERSATIONS = 4_096


def _strict_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "true" if default else "false").strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return raw == "true"


def _bounded_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number from {minimum:g} to {maximum:g}") from None
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be a number from {minimum:g} to {maximum:g}")
    return value


def readiness_url(gateway_url: str) -> str:
    """The one URL this module requests, derived from the configured base."""

    try:
        url = httpx.URL(gateway_url.rstrip("/"))
    except (httpx.InvalidURL, TypeError):
        raise ValueError("MODEL_GATEWAY_URL is invalid") from None
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
        raise ValueError("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")
    return str(url.copy_with(path=url.path.rstrip("/") + READINESS_PATH, query=READINESS_QUERY.encode("ascii")))


def classify_readiness_response(status_code: int, payload: object) -> GatewayModelState:
    """Map the gateway's ``/readyz`` answer onto the four states callers act on.

    * 200 is ``ready`` (also ``unverified`` pools: probing is off, so nothing
      here can learn more, and waiting would only add latency).
    * 503 whose pools are ``not_ready`` with a closed circuit is ``starting``:
      the gateway reached the upstream and it is booting.  This is the cold
      start the dispatcher waits out.
    * 503 with an open circuit is ``unavailable``: the gateway has stopped
      sending; waiting would not help, and the normal failure path applies.
    * anything else is ``unknown``, which callers treat like ``ready``: an
      unrecognised answer never delays a student.
    """

    if status_code == 200:
        return "ready"
    if status_code != 503 or not isinstance(payload, dict):
        return "unknown"
    pools = payload.get("pools")
    if not isinstance(pools, dict) or not pools:
        return "unknown"
    starting = False
    for pool in pools.values():
        if not isinstance(pool, dict):
            return "unknown"
        if pool.get("circuit") == "open" or pool.get("upstream") == "circuit_open":
            return "unavailable"
        if pool.get("upstream") == "not_ready":
            starting = True
    return "starting" if starting else "unknown"


def is_verified_ready(status_code: int, payload: object) -> bool:
    """Whether a ``/readyz`` answer is as much proof as the gateway can give.

    Stricter than ``classify_readiness_response``'s ``ready``: the gateway
    must have probed (``verified`` is true) and every pool must report its
    upstream ``ready``.  One exception: ``verified`` false with *every* pool
    ``unverified`` means the gateway may not probe at all (its evaluation
    ledger is on), so nothing a caller does can learn more and waiting would
    only spend the student's budget -- that 200 counts as proof.  A non-JSON
    200, or a 200 whose shape contradicts itself, proves nothing.
    """

    if status_code != 200 or not isinstance(payload, dict):
        return False
    pools = payload.get("pools")
    if not isinstance(pools, dict) or not pools or not all(isinstance(pool, dict) for pool in pools.values()):
        return False
    upstreams = {pool.get("upstream") for pool in pools.values()}
    if payload.get("verified") is True:
        return upstreams == {"ready"}
    return payload.get("verified") is False and upstreams == {"unverified"}


def _state_of(response: httpx.Response, *, require_verified: bool) -> GatewayModelState:
    """One ``/readyz`` answer as a state (shared by the async and the sync client)."""

    try:
        payload = response.json()
    except ValueError:
        payload = None
    state = classify_readiness_response(response.status_code, payload)
    if require_verified and state == "ready" and not is_verified_ready(response.status_code, payload):
        state = "starting"
    LOGGER.info("model_gateway_readiness outcome=%s status=%s", state, response.status_code)
    return state


class ModelGatewayReadiness:
    """Ask the gateway, without credentials or a body, whether the model is up."""

    def __init__(
        self,
        *,
        gateway_url: str,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS,
        ready_cache_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("readiness timeout must be within 30 seconds")
        if not 0 <= ready_cache_seconds <= MAX_READY_CACHE_SECONDS:
            raise ValueError("readiness ready cache must be within 10 seconds")
        self._url = readiness_url(gateway_url)
        self._timeout = timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(follow_redirects=False)
        # Plan 2026-11-11 wave 2.3 (``RAVEN_MODEL_READINESS_READY_CACHE_SECONDS``):
        # a plain ``ready`` is reused this long; ``starting``, ``unknown``,
        # ``unavailable`` and every ``require_verified`` question always ask.
        self._ready_cache_seconds = float(ready_cache_seconds)
        self._clock = clock
        self._ready_until = 0.0

    async def state(self, *, require_verified: bool = False) -> GatewayModelState:
        """The gateway's verdict on the model upstream.

        ``require_verified`` is for a caller that has already seen this model
        cold (the dispatcher, once an answer has waited): then only a verified
        ``ready`` (``is_verified_ready``) is ``ready``, and any other 200 is
        ``starting`` -- the gateway answered but has not proven the upstream,
        so a caller that is already waiting keeps waiting, within its own
        deadline (M13 T4, 2026-10-12).  ``unknown`` (no answer, or not a 200 or
        503 this module understands) and ``unavailable`` (circuit open) keep
        their meaning: waiting would not help.
        """

        if not require_verified and self._clock() < self._ready_until:
            return "ready"
        try:
            response = await self._client.get(
                self._url,
                headers={"accept": "application/json"},
                timeout=httpx.Timeout(self._timeout, connect=min(5.0, self._timeout)),
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - a failed probe must never fail a job or a route
            # The exception text can carry the upstream address; only its
            # class is logged.
            LOGGER.info("model_gateway_readiness outcome=error error_type=%s", type(error).__name__)
            self._ready_until = 0.0
            return "unknown"
        state = _state_of(response, require_verified=require_verified)
        if state == "ready" and not require_verified and self._ready_cache_seconds > 0:
            self._ready_until = self._clock() + self._ready_cache_seconds
        elif state != "ready":
            self._ready_until = 0.0
        return state

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class SyncModelGatewayReadiness:
    """The same probe for a synchronous caller: the library worker (2026-11-04).

    Called with no argument it is a ``model_wait.ModelReadinessProbe``: only a
    verified ``ready`` counts, because the worker calls it after it has seen
    the model cold.  It never raises; a failed request is ``unknown``.
    """

    def __init__(
        self, *, gateway_url: str, http_client: httpx.Client | None = None,
        timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS,
    ) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("readiness timeout must be within 30 seconds")
        self._url = readiness_url(gateway_url)
        self._timeout = timeout_seconds
        self._client = http_client or httpx.Client(follow_redirects=False)

    def __call__(self) -> GatewayModelState:
        try:
            response = self._client.get(
                self._url,
                headers={"accept": "application/json"},
                timeout=httpx.Timeout(self._timeout, connect=min(5.0, self._timeout)),
            )
        except Exception as error:  # noqa: BLE001 - a failed probe is "unknown", never a worker failure
            LOGGER.info("model_gateway_readiness outcome=error error_type=%s", type(error).__name__)
            return "unknown"
        return _state_of(response, require_verified=True)


@dataclass(frozen=True)
class WakeOnOpenSettings:
    enabled: bool = True
    conversation_cooldown_seconds: float = DEFAULT_WAKE_COOLDOWN_SECONDS
    global_interval_seconds: float = DEFAULT_WAKE_GLOBAL_INTERVAL_SECONDS

    @classmethod
    def from_environment(cls) -> "WakeOnOpenSettings":
        return cls(
            enabled=_strict_bool("RAVEN_CHAT_WAKE_ON_OPEN", True),
            conversation_cooldown_seconds=_bounded_float(
                "RAVEN_CHAT_WAKE_ON_OPEN_COOLDOWN_SECONDS", DEFAULT_WAKE_COOLDOWN_SECONDS,
                minimum=30.0, maximum=3_600.0,
            ),
            global_interval_seconds=_bounded_float(
                "RAVEN_CHAT_WAKE_ON_OPEN_GLOBAL_INTERVAL_SECONDS", DEFAULT_WAKE_GLOBAL_INTERVAL_SECONDS,
                minimum=1.0, maximum=600.0,
            ),
        )


class ModelGatewayWarmer:
    """Wake-on-open: at most one readiness request per conversation per cooldown.

    ``wake`` never blocks the caller and never raises: it schedules one
    background readiness request and returns whether it did.  Three bounds
    apply, in order: a conversation woken within the cooldown is skipped; a
    request already in flight absorbs every other wake (singleflight); and
    no two requests start within the global interval.  The conversation key
    lives only in this bounded in-memory map and is never logged.
    """

    def __init__(
        self,
        *,
        readiness: ModelGatewayReadiness,
        settings: WakeOnOpenSettings = WakeOnOpenSettings(),
        clock: Callable[[], float] = time.monotonic,
        max_tracked: int = MAX_TRACKED_WAKE_CONVERSATIONS,
    ) -> None:
        self._readiness = readiness
        self._settings = settings
        self._clock = clock
        self._max_tracked = max_tracked
        self._woken: OrderedDict[tuple[str, str, str], float] = OrderedDict()
        self._last_request_at: float | None = None
        self._inflight: asyncio.Task[None] | None = None

    def wake(self, *, owner_user_id: str, site: str, channel_id: str) -> bool:
        if not self._settings.enabled:
            return False
        now = self._clock()
        key = (owner_user_id, site, channel_id)
        last = self._woken.get(key)
        if last is not None and now - last < self._settings.conversation_cooldown_seconds:
            return False
        if self._inflight is not None and not self._inflight.done():
            return False
        if self._last_request_at is not None and now - self._last_request_at < self._settings.global_interval_seconds:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        self._woken[key] = now
        self._woken.move_to_end(key)
        while len(self._woken) > self._max_tracked:
            self._woken.popitem(last=False)
        self._last_request_at = now
        self._inflight = loop.create_task(self._probe_once())
        return True

    async def _probe_once(self) -> None:
        try:
            await self._readiness.state()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - background wake is best-effort
            LOGGER.info("model_gateway_wake outcome=error error_type=%s", type(error).__name__)

    async def close(self) -> None:
        task = self._inflight
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - shutdown must not fail on a wake
                pass
        await self._readiness.close()
