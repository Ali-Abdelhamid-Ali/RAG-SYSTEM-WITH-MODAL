"""How many questions the dispatcher works on at once, and what sizes its threads.

The capacity plan (2026-11-09, phase 3.1): one container must accept and
answer 300 questions sent in the same second.  The GPU is the real resource,
and the work that waits for it waits in an orderly queue; nothing on the way
may refuse a question early or starve another kind of work.  This module holds
the dispatcher's typed capacity settings and the small runtime pieces they
size; ``raven_job_service`` applies them.

* ``RAVEN_JOB_DISPATCH_CONCURRENCY`` -- answers generated at once (1..512).
  One claim loop keeps up to this many answers running, instead of one loop
  per slot that polled the job table on its own.
* ``RAVEN_JOB_DELIVERY_CONCURRENCY`` -- answers published to Raven at once.
  Small on purpose: it protects the university's Frappe.
* ``RAVEN_JOB_RETRIEVAL_THREADS`` -- worker threads for library retrieval
  (embedding, Qdrant, rerank), which can hold a thread for a minute.
* ``RAVEN_JOB_RAVEN_THREADS`` -- worker threads for direct Frappe reads
  (history, sources, images); bounded by the Frappe REST pool anyway.
* ``RAVEN_JOB_DB_THREADS`` -- every other blocking call (the short database
  transactions).  ``0`` sizes it to the dispatcher's database pool
  (``DB_POOL_SIZE`` + ``DB_MAX_OVERFLOW``), so a database call waits for a
  thread, never for a pooled connection (whose wait times out).
* ``RAVEN_JOB_GPU_GATE_CACHE_SECONDS`` -- how long one answer of the local
  ``gpu-control`` gate is reused, instead of a blocking call before every
  claim.  ``0`` asks before every claim (the earlier behaviour).
  ``RAVEN_JOB_GPU_GATE_RETRY_SECONDS`` is the pause after a "not ready".
* ``RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS`` -- how long an acceptance waits for
  the queue's quota locks (MariaDB ``GET_LOCK``) before the queue counts as
  busy.  ``0`` keeps the earlier zero-wait lock with a short client backoff,
  under which a burst of 300 saw false "queue full" (503) answers.
* ``RAVEN_JOB_COLD_START_PAUSE_MARGIN_SECONDS`` -- plan 2026-11-11 wave 2.4.
  While the model is starting, the generation loop stops claiming (one
  readiness probe per pause step instead of a claim, a probe and a requeue
  per waiting question) until this many seconds before the earliest queue
  deadline of the questions this dispatcher requeued; then it claims as
  before, so a question past its deadline still fails with its notice.
  ``0`` (the default) never pauses: the earlier behaviour.

Each bound below is the range a value is checked against; the defaults are
the code defaults, and production sets its measured values in
``infrastructure/production/compose.yml``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import os
import time

import anyio

__all__ = [
    "CachedReadinessGate",
    "ColdStartClaimPause",
    "DispatcherCapacitySettings",
    "DispatcherThreadLimiters",
    "MAX_DISPATCH_CONCURRENCY",
]

#: The concurrency ceiling (was a hard 2).  Above the 300 the plan needs, with
#: room to measure; the GPU, not this number, is the real bound.
MAX_DISPATCH_CONCURRENCY = 512
_BOUNDS: dict[str, tuple[str, float, float, float, bool]] = {
    # field: (env name, default, minimum, maximum, integer)
    "delivery_concurrency": ("RAVEN_JOB_DELIVERY_CONCURRENCY", 8, 1, 64, True),
    "retrieval_threads": ("RAVEN_JOB_RETRIEVAL_THREADS", 40, 1, 1024, True),
    "raven_threads": ("RAVEN_JOB_RAVEN_THREADS", 10, 1, 256, True),
    "db_threads": ("RAVEN_JOB_DB_THREADS", 0, 0, 1024, True),
    "gpu_gate_cache_seconds": ("RAVEN_JOB_GPU_GATE_CACHE_SECONDS", 5.0, 0.0, 60.0, False),
    "gpu_gate_retry_seconds": ("RAVEN_JOB_GPU_GATE_RETRY_SECONDS", 2.0, 0.1, 60.0, False),
    "accept_lock_wait_seconds": ("RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS", 30.0, 0.0, 120.0, False),
    "cold_start_pause_margin_seconds": ("RAVEN_JOB_COLD_START_PAUSE_MARGIN_SECONDS", 0.0, 0.0, 120.0, False),
    "quarantine_interval_seconds": ("RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS", 0.0, 0.0, 60.0, False),
}


def _bounded(name: str, raw: str, minimum: float, maximum: float, integer: bool) -> float:
    try:
        value = int(raw) if integer else float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be {'an integer' if integer else 'a number'}") from error
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum:g} and {maximum:g}")
    return value


@dataclass(frozen=True)
class DispatcherCapacitySettings:
    """The dispatcher's capacity knobs (see the module docstring)."""

    delivery_concurrency: int = 8
    retrieval_threads: int = 40
    raven_threads: int = 10
    #: ``0``: the dispatcher's database pool size plus its overflow.
    db_threads: int = 0
    gpu_gate_cache_seconds: float = 5.0
    #: The pause after the gate said "not ready" (was a literal 2 s).
    gpu_gate_retry_seconds: float = 2.0
    accept_lock_wait_seconds: float = 30.0
    #: ``0``: never pause claims while the model starts (see the docstring).
    cold_start_pause_margin_seconds: float = 0.0
    #: Plan 2026-11-23, Part 3: the expired-generation sweep runs at most this
    #: often per process (``0``: before every claim, as before).  A generation
    #: lease lasts minutes, so a few seconds only delay making a crashed
    #: generation visible; idle, the sweep was a quarter of all polling SQL.
    quarantine_interval_seconds: float = 0.0

    def __post_init__(self) -> None:
        for field_name, (env_name, _default, minimum, maximum, integer) in _BOUNDS.items():
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (integer and not isinstance(value, int)):
                raise ValueError(f"{env_name} must be {'an integer' if integer else 'a number'}")
            _bounded(env_name, str(value), minimum, maximum, integer)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "DispatcherCapacitySettings":
        env = os.environ if environ is None else environ
        values = {}
        for field_name, (env_name, default, minimum, maximum, integer) in _BOUNDS.items():
            raw = (env.get(env_name) or "").strip() or str(default)
            values[field_name] = _bounded(env_name, raw, minimum, maximum, integer)
        return cls(**values)

    def database_threads(self, *, pool_size: int, max_overflow: int) -> int:
        """Threads for database calls: the explicit value, else every pooled connection."""

        return self.db_threads or max(1, int(pool_size) + int(max_overflow))


class ColdStartClaimPause:
    """When the generation loop may stop claiming while the model starts (wave 2.4).

    It knows only the deadlines of the questions this process requeued for a
    starting model.  It is active while the earliest of them is more than
    ``margin_seconds`` away; the caller then probes readiness once and claims
    nothing while the model is still starting.  At the margin, or once the
    model is ready (``resume``), claiming goes on as before, which is where an
    expired question is failed.  A question no process has claimed yet is
    newer than every known one, so its deadline is later than the resumption.
    """

    def __init__(self, *, margin_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._margin = float(margin_seconds)
        self._clock = clock
        self._earliest: float | None = None

    @property
    def enabled(self) -> bool:
        return self._margin > 0

    def note_wait(self, *, seconds_to_deadline: float) -> None:
        """Record one requeued question's queue deadline."""

        if not self.enabled:
            return
        deadline = self._clock() + max(0.0, float(seconds_to_deadline))
        self._earliest = deadline if self._earliest is None else min(self._earliest, deadline)

    def active(self) -> bool:
        if self._earliest is None:
            return False
        if self._clock() >= self._earliest - self._margin:
            self._earliest = None  # claim again; requeued questions record afresh
            return False
        return True

    def resume(self) -> None:
        self._earliest = None


@dataclass(frozen=True)
class DispatcherThreadLimiters:
    """The separate thread budgets of one dispatcher event loop.

    ``retrieval`` and ``raven`` are passed explicitly to the calls they bound;
    every other blocking call uses anyio's default limiter, which ``install``
    resizes to the database budget.  A retrieval that holds its thread for a
    minute can therefore never take the thread a short database transaction
    needs.
    """

    retrieval: anyio.CapacityLimiter
    raven: anyio.CapacityLimiter

    @classmethod
    def install(cls, settings: DispatcherCapacitySettings, *, database_threads: int) -> "DispatcherThreadLimiters":
        """Resize the running loop's default limiter and build the two others (inside the loop)."""

        anyio.to_thread.current_default_thread_limiter().total_tokens = database_threads
        return cls(
            retrieval=anyio.CapacityLimiter(settings.retrieval_threads),
            raven=anyio.CapacityLimiter(settings.raven_threads),
        )


class CachedReadinessGate:
    """Reuse one answer of a blocking readiness check for ``cache_seconds``.

    Concurrent callers share one check in flight.  ``cache_seconds=0`` checks
    on every call, as before.  The check runs in a worker thread.
    """

    def __init__(
        self,
        check: Callable[[], bool],
        *,
        cache_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(cache_seconds, bool) or not 0 <= float(cache_seconds) <= 60:
            raise ValueError("readiness cache must be between 0 and 60 seconds")
        self._check = check
        self._cache_seconds = float(cache_seconds)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._value: bool | None = None
        self._expires_at = 0.0

    async def ready(self) -> bool:
        async with self._lock:
            if self._value is not None and self._clock() < self._expires_at:
                return self._value
            value = bool(await anyio.to_thread.run_sync(self._check))
            self._value = value
            self._expires_at = self._clock() + self._cache_seconds
            return value
