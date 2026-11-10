"""Upstream-pool admission with priority classes, circuit breaking and rate limits.

Admission rule (per pool, per replica)
--------------------------------------
``C`` = capacity, ``R`` = interactive reserve, ``B = C - R``.

* ``interactive`` is admitted while ``in_flight < C``;
* ``batch`` is admitted while ``in_flight < B`` -- it may never take one of the
  last ``R`` free slots, whoever holds the others.

So whenever interactive is refused (``in_flight == C``) batch has already been
refused (``C > B``), batch is throttled first, and ``R`` slots are always free
for interactive work that arrives while batch is busy.  A per-route ceiling
inside the pool applies on top of the class rule.

Bounded queueing
----------------
Batch never waits: a refusal is immediate, 429 with a longer ``Retry-After``.
Interactive may wait at most ``pool_queue_wait_seconds`` (validated <= 5 s) in a
queue of at most ``pool_queue_max_waiters`` entries; a full queue or an
expired wait is an immediate 429.  Nothing piles up until a caller times out.
Every refusal here happens before any upstream request and before any paid
allocation unit is committed, so the gateway marks it ``not-dispatched``.

Circuit breaker (per pool, per process)
---------------------------------------
* **closed -> open** after ``breaker_failure_threshold`` *consecutive* failed
  upstream outcomes (network error, upstream 5xx, retry deadline, failed
  generation readiness, mid-stream transport error).  A 2xx/4xx outcome resets
  the count: a 4xx is the caller's problem, not the upstream's.
* **open**: every request is refused at once -- 503, ``Retry-After`` = seconds
  left open, ``X-RAG-Dispatch-State: not-dispatched`` -- never a timeout.
* **open -> half-open** once ``breaker_open_seconds`` have passed.
* **half-open** admits at most ``breaker_half_open_max_probes`` concurrent trial
  requests; others are refused as if open.  One trial failure re-opens it;
  ``breaker_close_successes`` trial successes close it.

State is per replica: each replica learns independently, which errs towards
refusing early, never towards admitting more.
"""

from __future__ import annotations

import asyncio
from collections import deque
import math
import time
from typing import Callable

from scr.observability import log_metric

from .config import PRIORITY_BATCH, PRIORITY_CLASSES, PRIORITY_INTERACTIVE, PoolPlan
from . import telemetry


def pool_route_label(label: str) -> str:
    """A pool label (``chat+rerank``) as a log ``route_label`` (``chat_rerank``)."""

    return label.replace("+", "_")


class AdmissionRefused(Exception):
    """A gateway-owned refusal before dispatch, with a closed-vocabulary reason."""

    def __init__(self, reason: str, retry_after: int) -> None:
        if reason not in telemetry.REFUSAL_REASONS:
            raise ValueError("unknown refusal reason")
        super().__init__(reason)
        self.reason = reason
        self.retry_after = max(1, int(retry_after))


def parse_priority(values: list[str]) -> str:
    """Return the declared class, ``interactive`` when absent.

    Exactly one header with exactly ``interactive`` or ``batch`` (surrounding
    whitespace ignored, case significant).  Anything else is refused: a typo
    in the ingestion worker must not silently promote bulk work to
    interactive.
    """

    if not values:
        return PRIORITY_INTERACTIVE
    if len(values) != 1:
        raise ValueError("duplicate priority header")
    value = values[0].strip()
    if value not in PRIORITY_CLASSES:
        raise ValueError("unknown priority class")
    return value


class PoolSlot:
    """One admitted request. ``release`` is idempotent."""

    __slots__ = ("_pool", "route", "priority", "_released")

    def __init__(self, pool: "PoolAdmission", route: str, priority: str) -> None:
        self._pool = pool
        self.route = route
        self.priority = priority
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._pool._release(self)


class PoolAdmission:
    """Admission for one upstream pool in this process."""

    def __init__(
        self,
        plan: PoolPlan,
        *,
        max_waiters: int,
        wait_seconds: float,
        batch_retry_after: int,
    ) -> None:
        self.plan = plan
        self.label = plan.label
        self.capacity = plan.capacity
        self.reserve = plan.interactive_reserve
        self.route_ceilings = dict(plan.route_ceilings)
        self.max_waiters = max_waiters
        self.wait_seconds = wait_seconds
        self.batch_retry_after = batch_retry_after
        self.inflight = 0
        self.by_priority = {priority: 0 for priority in PRIORITY_CLASSES}
        self.by_route = {route: 0 for route in plan.routes}
        self._waiters: deque[tuple[str, asyncio.Future[PoolSlot]]] = deque()
        telemetry.POOL_CAPACITY.labels(self.label, "capacity").set(self.capacity)
        telemetry.POOL_CAPACITY.labels(self.label, "interactive_reserve").set(self.reserve)
        telemetry.POOL_CAPACITY.labels(self.label, "batch_ceiling").set(plan.batch_ceiling)
        for priority in PRIORITY_CLASSES:
            telemetry.POOL_INFLIGHT.labels(self.label, priority).set(0)
        telemetry.POOL_QUEUE_DEPTH.labels(self.label).set(0)

    @property
    def queue_depth(self) -> int:
        return len(self._waiters)

    def _class_limit(self, priority: str) -> int:
        return self.capacity if priority == PRIORITY_INTERACTIVE else self.capacity - self.reserve

    def _refusal_reason(self, route: str, priority: str) -> str | None:
        if self.inflight >= self._class_limit(priority):
            return "pool_capacity"
        if self.by_route[route] >= self.route_ceilings[route]:
            return "route_capacity"
        return None

    def _admit(self, route: str, priority: str) -> PoolSlot:
        self.inflight += 1
        self.by_priority[priority] += 1
        self.by_route[route] += 1
        telemetry.POOL_INFLIGHT.labels(self.label, priority).set(self.by_priority[priority])
        return PoolSlot(self, route, priority)

    async def acquire(self, route: str, priority: str) -> PoolSlot:
        if route not in self.by_route:
            raise KeyError(route)
        if priority not in PRIORITY_CLASSES:
            raise ValueError("unknown priority class")
        reason = self._refusal_reason(route, priority)
        queued_ahead = any(waiting_route == route for waiting_route, _ in self._waiters)
        if reason is None and not (priority == PRIORITY_INTERACTIVE and queued_ahead):
            return self._admit(route, priority)
        if priority == PRIORITY_BATCH:
            raise AdmissionRefused(reason or "pool_capacity", self.batch_retry_after)
        if self.wait_seconds <= 0 or len(self._waiters) >= self.max_waiters:
            raise AdmissionRefused("queue_full", 1)
        future: asyncio.Future[PoolSlot] = asyncio.get_running_loop().create_future()
        entry = (route, future)
        self._waiters.append(entry)
        telemetry.POOL_QUEUE_DEPTH.labels(self.label).set(len(self._waiters))
        try:
            await asyncio.wait({future}, timeout=self.wait_seconds)
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                future.result().release()
            else:
                self._forget(entry)
            raise
        if future.done() and not future.cancelled():
            return future.result()
        self._forget(entry)
        raise AdmissionRefused("queue_timeout", 1)

    def _forget(self, entry: tuple[str, asyncio.Future[PoolSlot]]) -> None:
        try:
            self._waiters.remove(entry)
        except ValueError:
            pass
        if not entry[1].done():
            entry[1].cancel()
        telemetry.POOL_QUEUE_DEPTH.labels(self.label).set(len(self._waiters))

    def _release(self, slot: PoolSlot) -> None:
        self.inflight -= 1
        self.by_priority[slot.priority] -= 1
        self.by_route[slot.route] -= 1
        telemetry.POOL_INFLIGHT.labels(self.label, slot.priority).set(self.by_priority[slot.priority])
        self._wake()

    def _wake(self) -> None:
        """Hand freed capacity to queued interactive requests, oldest first."""

        if not self._waiters:
            return
        remaining: deque[tuple[str, asyncio.Future[PoolSlot]]] = deque()
        while self._waiters:
            route, future = self._waiters.popleft()
            if future.done():
                continue
            if self._refusal_reason(route, PRIORITY_INTERACTIVE) is None:
                future.set_result(self._admit(route, PRIORITY_INTERACTIVE))
            else:
                remaining.append((route, future))
        self._waiters = remaining
        telemetry.POOL_QUEUE_DEPTH.labels(self.label).set(len(self._waiters))


CLOSED = "closed"
HALF_OPEN = "half_open"
OPEN = "open"


class BreakerPermit:
    """Settle exactly once: ``success``, ``failure`` or ``cancel`` (no outcome)."""

    __slots__ = ("_breaker", "trial", "_settled")

    def __init__(self, breaker: "CircuitBreaker", trial: bool) -> None:
        self._breaker = breaker
        self.trial = trial
        self._settled = False

    def _settle(self, outcome: str) -> None:
        if self._settled:
            return
        self._settled = True
        self._breaker._settle(self, outcome)

    def success(self) -> None:
        self._settle("success")

    def failure(self) -> None:
        self._settle("failure")

    def cancel(self) -> None:
        self._settle("cancel")


class CircuitBreaker:
    def __init__(
        self,
        label: str,
        *,
        failure_threshold: int,
        open_seconds: float,
        half_open_max_probes: int,
        close_successes: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.label = label
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self.half_open_max_probes = half_open_max_probes
        self.close_successes = close_successes
        self._clock = clock
        self._state = CLOSED
        self.consecutive_failures = 0
        self._opened_at = 0.0
        self._half_open_inflight = 0
        self._half_open_successes = 0
        telemetry.CIRCUIT_STATE.labels(label).set(telemetry.CIRCUIT_STATE_VALUE[CLOSED])

    @property
    def state(self) -> str:
        if self._state == OPEN and self._clock() - self._opened_at >= self.open_seconds:
            self._transition(HALF_OPEN)
        return self._state

    def _transition(self, state: str) -> None:
        self._state = state
        if state == OPEN:
            self._opened_at = self._clock()
        if state in {OPEN, HALF_OPEN}:
            self._half_open_successes = 0
        if state == CLOSED:
            self.consecutive_failures = 0
        telemetry.CIRCUIT_STATE.labels(self.label).set(telemetry.CIRCUIT_STATE_VALUE[state])
        telemetry.CIRCUIT_TRANSITIONS.labels(self.label, state).inc()
        # One line per transition: which pool, into which state, after how many failures.
        log_metric(
            "medmo_gateway", stage="admission", provider="gateway",
            route_label=pool_route_label(self.label), transition=f"circuit_{state}",
            count=self.consecutive_failures,
        )

    def retry_after(self) -> int:
        if self._state == OPEN:
            return max(1, math.ceil(self.open_seconds - (self._clock() - self._opened_at)))
        return 1

    def admit(self) -> BreakerPermit:
        state = self.state
        if state == OPEN:
            raise AdmissionRefused("circuit_open", self.retry_after())
        if state == HALF_OPEN:
            if self._half_open_inflight >= self.half_open_max_probes:
                raise AdmissionRefused("circuit_open", 1)
            self._half_open_inflight += 1
            return BreakerPermit(self, trial=True)
        return BreakerPermit(self, trial=False)

    def record_failure(self) -> None:
        """A failure observed outside a permit, e.g. a mid-stream transport error."""

        self._on_failure()

    def _settle(self, permit: BreakerPermit, outcome: str) -> None:
        if permit.trial:
            self._half_open_inflight = max(0, self._half_open_inflight - 1)
        if outcome == "success":
            self._on_success()
        elif outcome == "failure":
            self._on_failure()

    def _on_success(self) -> None:
        self.consecutive_failures = 0
        if self.state == HALF_OPEN:
            self._half_open_successes += 1
            if self._half_open_successes >= self.close_successes:
                self._transition(CLOSED)

    def _on_failure(self) -> None:
        state = self.state
        if state == HALF_OPEN:
            self._transition(OPEN)
        elif state == CLOSED:
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.failure_threshold:
                self._transition(OPEN)


class FixedWindowRateLimiter:
    """Per-tenant, per-process window that throttles batch before interactive.

    ``limit`` and ``interactive_reserve`` are the per-replica numbers from
    ``plan_admission``.  Both classes count against one window; batch is
    refused once the window has fewer than ``interactive_reserve`` requests
    left, so a tenant's ingestion can never spend the requests its students
    need.  Enforce any absolute global limit at the edge.
    """

    def __init__(self, limit: int, interactive_reserve: int = 0) -> None:
        self.limit = limit
        self.interactive_reserve = interactive_reserve
        self._buckets: dict[str, tuple[float, int]] = {}
        self._lock = asyncio.Lock()

    async def check(self, key_id: str, priority: str = PRIORITY_INTERACTIVE) -> int | None:
        limit = self.limit if priority == PRIORITY_INTERACTIVE else self.limit - self.interactive_reserve
        now = time.monotonic()
        async with self._lock:
            window_start, count = self._buckets.get(key_id, (now, 0))
            if now - window_start >= 60:
                window_start, count = now, 0
            if count >= limit:
                return max(1, int(60 - (now - window_start)))
            self._buckets[key_id] = (window_start, count + 1)
        return None
