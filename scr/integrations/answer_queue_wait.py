"""How long an answer waits in the durable queue for the model, and how often it looks.

The owner's decision (2026-11-01): a student's question never fails only
because the GPU is asleep (Modal scale-to-zero, a cold start of about two to
five minutes) or busy at its maximum.  It waits in the dispatcher's job table
-- never in a held HTTP connection -- until it is answered, up to **one**
overall deadline measured from the job's durable acceptance
(``rag_chat_jobs.accepted_at``).  Past the deadline it fails through the
existing student-facing failure notice.

This module is the policy only: the typed settings, the two waiting kinds and
the pure arithmetic of the deadline and the backoff.  The dispatcher
(``raven_job_service.RavenJobDispatcher``) applies it; nothing here performs
I/O or reads the environment outside ``from_environment``.

Three waits share the deadline:

* the readiness probe answers ``starting`` (the model is booting);
* a retrieval embedding or rerank call is refused because the upstream is
  cold, unavailable or at capacity; and
* a generation call is refused *provably before dispatch* (a gateway
  ``429``/``503`` carrying ``X-RAG-Dispatch-State: not-dispatched``).

The backoff starts at ``poll_seconds`` and doubles up to
``max_delay_seconds``.  It is derived from the durable time the job has
already spent since its first claim, so a restart or a second dispatcher
continues it instead of starting over: waiting ``max(poll, elapsed)`` doubles
the elapsed time each round, which is the doubling sequence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import os

__all__ = [
    "AnswerQueueWaitSettings",
    "DEFAULT_QUEUE_MAX_WAIT_SECONDS",
    "DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS",
    "DEFAULT_QUEUE_WAIT_POLL_SECONDS",
    "MAX_QUEUE_MAX_WAIT_SECONDS",
    "QUEUE_MAX_WAIT_ENV",
    "QUEUE_WAIT_MAX_DELAY_ENV",
    "QUEUE_WAIT_POLL_ENV",
    "RETIRED_QUEUE_WAIT_ENVS",
    "WaitDecision",
    "next_wait",
    "queue_deadline",
]

#: The overall wait, from acceptance, before a waiting answer fails.
QUEUE_MAX_WAIT_ENV = "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS"
#: The first delay between two looks at a cold or busy model.
QUEUE_WAIT_POLL_ENV = "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS"
#: The longest delay the doubling backoff reaches.
QUEUE_WAIT_MAX_DELAY_ENV = "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS"
#: Names this setting replaced (2026-11-01).  They are ignored; the composition
#: root logs a warning if one is still set, so an old environment is visible.
RETIRED_QUEUE_WAIT_ENVS = (
    "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS",
    "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS",
)

#: Eight minutes: the owner's number.
DEFAULT_QUEUE_MAX_WAIT_SECONDS = 480.0
#: The ceiling.  A selected-library answer has a fixed 600 s end-to-end
#: deadline from acceptance and retrieval keeps a 120 s search deadline, so a
#: longer wait could never be followed by a grounded answer.
MAX_QUEUE_MAX_WAIT_SECONDS = 480.0
DEFAULT_QUEUE_WAIT_POLL_SECONDS = 5.0
MIN_QUEUE_WAIT_POLL_SECONDS = 0.5
MAX_QUEUE_WAIT_POLL_SECONDS = 30.0
DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS = 30.0
MAX_QUEUE_WAIT_MAX_DELAY_SECONDS = 120.0
#: The shortest requeue the deadline arithmetic may ask for, so the last
#: wait before the deadline is never a busy loop.
MIN_REQUEUE_DELAY_SECONDS = 0.5


def _bounded_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number from {minimum:g} to {maximum:g}") from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be a number from {minimum:g} to {maximum:g}")
    return value


@dataclass(frozen=True)
class AnswerQueueWaitSettings:
    """The one deadline and the backoff of a waiting answer.

    ``max_wait_seconds`` 0 disables waiting: a cold or busy model then takes
    the old failure paths at once.
    The composition root reads it once (``RavenJobRuntimeSettings``) and logs
    a warning when a retired name (``RETIRED_QUEUE_WAIT_ENVS``) is still set.
    """

    max_wait_seconds: float = DEFAULT_QUEUE_MAX_WAIT_SECONDS
    poll_seconds: float = DEFAULT_QUEUE_WAIT_POLL_SECONDS
    max_delay_seconds: float = DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS

    def __post_init__(self) -> None:
        for name in ("max_wait_seconds", "poll_seconds", "max_delay_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if not 0 <= self.max_wait_seconds <= MAX_QUEUE_MAX_WAIT_SECONDS:
            raise ValueError(f"{QUEUE_MAX_WAIT_ENV} must be from 0 to {MAX_QUEUE_MAX_WAIT_SECONDS:g}")
        if not MIN_QUEUE_WAIT_POLL_SECONDS <= self.poll_seconds <= MAX_QUEUE_WAIT_POLL_SECONDS:
            raise ValueError(
                f"{QUEUE_WAIT_POLL_ENV} must be from {MIN_QUEUE_WAIT_POLL_SECONDS:g} to {MAX_QUEUE_WAIT_POLL_SECONDS:g}"
            )
        if not self.poll_seconds <= self.max_delay_seconds <= MAX_QUEUE_WAIT_MAX_DELAY_SECONDS:
            raise ValueError(
                f"{QUEUE_WAIT_MAX_DELAY_ENV} must be from {QUEUE_WAIT_POLL_ENV} to {MAX_QUEUE_WAIT_MAX_DELAY_SECONDS:g}"
            )

    @property
    def enabled(self) -> bool:
        return self.max_wait_seconds > 0

    @classmethod
    def from_environment(cls) -> "AnswerQueueWaitSettings":
        return cls(
            max_wait_seconds=_bounded_float(
                QUEUE_MAX_WAIT_ENV, DEFAULT_QUEUE_MAX_WAIT_SECONDS, minimum=0.0, maximum=MAX_QUEUE_MAX_WAIT_SECONDS,
            ),
            poll_seconds=_bounded_float(
                QUEUE_WAIT_POLL_ENV, DEFAULT_QUEUE_WAIT_POLL_SECONDS,
                minimum=MIN_QUEUE_WAIT_POLL_SECONDS, maximum=MAX_QUEUE_WAIT_POLL_SECONDS,
            ),
            max_delay_seconds=_bounded_float(
                QUEUE_WAIT_MAX_DELAY_ENV, DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS,
                minimum=MIN_QUEUE_WAIT_POLL_SECONDS, maximum=MAX_QUEUE_WAIT_MAX_DELAY_SECONDS,
            ),
        )


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    # MariaDB DATETIME carries no zone; its contract is UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def queue_deadline(
    *, accepted_at: object, first_claimed_at: object, now: datetime, settings: AnswerQueueWaitSettings,
) -> datetime:
    """The instant a waiting answer stops waiting: acceptance plus the max wait.

    ``accepted_at`` is durable and immutable, so no restart, claim or retry
    can grant a second window.  A job without it (a hand-built or legacy
    row) falls back to its first claim, then to ``now``.
    """

    start = _utc(accepted_at) or _utc(first_claimed_at) or now
    return start + timedelta(seconds=settings.max_wait_seconds)


@dataclass(frozen=True)
class WaitDecision:
    """``expired`` -- fail now; otherwise requeue after ``delay_seconds``."""

    expired: bool
    delay_seconds: float = 0.0


def next_wait(
    *, accepted_at: object, first_claimed_at: object, now: datetime, settings: AnswerQueueWaitSettings,
) -> WaitDecision:
    """Whether a waiting answer may wait once more, and for how long.

    The delay is ``max(poll, elapsed since first claim)`` capped at
    ``max_delay_seconds`` and at the time left before the deadline (never
    below ``MIN_REQUEUE_DELAY_SECONDS``): 5, 5, 10, 20, 30, 30 ... seconds
    with the defaults.
    """

    deadline = queue_deadline(
        accepted_at=accepted_at, first_claimed_at=first_claimed_at, now=now, settings=settings,
    )
    remaining = (deadline - now).total_seconds()
    if remaining <= 0:
        return WaitDecision(expired=True)
    first = _utc(first_claimed_at) or _utc(accepted_at) or now
    elapsed = max(0.0, (now - first).total_seconds())
    delay = min(max(settings.poll_seconds, elapsed), settings.max_delay_seconds)
    return WaitDecision(expired=False, delay_seconds=max(MIN_REQUEUE_DELAY_SECONDS, min(delay, remaining)))

