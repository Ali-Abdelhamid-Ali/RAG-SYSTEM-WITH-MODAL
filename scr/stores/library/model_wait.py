"""The library worker waits for a cold GPU instead of failing its jobs (owner, 2026-11-04).

The model scales to zero, and its first minutes after a wake answer every
embedding call with ``503``.  On 2026-11-04 the first full LMS sync met that
cold start: six index jobs failed once and were retried, spending one of their
three attempts on a model that was only booting.  The owner's rule: while the
GPU starts, the worker takes no new work; the jobs stay queued, and once the
model is ready it takes them all.

``ModelWaitGate`` is that policy, and nothing else:

* a job whose embedding call met a cold or unavailable model is requeued
  **without spending an attempt** (``cold_start_seen`` says so), and the gate
  closes;
* while the gate is closed the worker claims nothing.  Every ``poll_seconds``
  it asks the gateway's readiness probe (which also wakes the model), and the
  gate opens on a verified ``ready``;
* the wait is bounded by ``max_wait_seconds``.  A model that never comes up
  opens the gate anyway and stops the refunds until the model is seen ready
  again, so a broken GPU still ends in the normal retry budget -- never an
  endless loop.

The probe is a port the composition root fills; a worker without one (the
plain ``python -m scr.stores.library.worker``) keeps the old behaviour.

Proactive gate (release 2026-11-08, C1).  Waiting only after a job failed
costs that job a cold-start error.  ``gpu_claim_allowed`` asks first: an
``index``/``reindex`` job is claimed only while the last verified ``ready`` is
fresher than ``RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS`` (an embedding that just
succeeded counts as one).  The probe wakes the GPU, so it runs **only** when a
GPU job is actually due; with none due nothing is probed and the scale-to-zero
GPU stays asleep.  Cleanup and ``lms_sync`` jobs never need the model and are
claimed regardless.  The same ``max_wait_seconds`` bounds the wait.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import os
import time
from typing import Literal, Protocol

__all__ = [
    "LibraryModelWaitSettings",
    "ModelReadinessProbe",
    "ModelState",
    "ModelWaitGate",
]

LOGGER = logging.getLogger("raven.library.model_wait")

#: The four verdicts of the gateway's readiness probe (``model_gateway_readiness``).
ModelState = Literal["ready", "starting", "unavailable", "unknown"]

ENABLED_ENV = "RAVEN_LIBRARY_MODEL_WAIT_ENABLED"
MAX_WAIT_ENV = "RAVEN_LIBRARY_MODEL_WAIT_MAX_SECONDS"
POLL_ENV = "RAVEN_LIBRARY_MODEL_WAIT_POLL_SECONDS"
READY_TTL_ENV = "RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS"
PROACTIVE_ENV = "RAVEN_LIBRARY_MODEL_WAIT_PROACTIVE"

#: Fifteen minutes: three times the ~5 minute cold start measured on Modal.
DEFAULT_MAX_WAIT_SECONDS = 900.0
MIN_MAX_WAIT_SECONDS, MAX_MAX_WAIT_SECONDS = 60.0, 3_600.0
DEFAULT_POLL_SECONDS = 10.0
MIN_POLL_SECONDS, MAX_POLL_SECONDS = 1.0, 60.0
#: Below the container's 300 s scale-down window, so a fresh ``ready`` is never stale-warm.
DEFAULT_READY_TTL_SECONDS = 120.0
MIN_READY_TTL_SECONDS, MAX_READY_TTL_SECONDS = 10.0, 290.0


class ModelReadinessProbe(Protocol):
    """One readiness look at the model upstream; never raises (an error is ``unknown``)."""

    def __call__(self) -> ModelState: ...


@dataclass(frozen=True, slots=True)
class LibraryModelWaitSettings:
    enabled: bool = True
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS
    poll_seconds: float = DEFAULT_POLL_SECONDS
    ready_ttl_seconds: float = DEFAULT_READY_TTL_SECONDS
    proactive: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{ENABLED_ENV} must be true or false")
        if not MIN_MAX_WAIT_SECONDS <= self.max_wait_seconds <= MAX_MAX_WAIT_SECONDS:
            raise ValueError(f"{MAX_WAIT_ENV} must be {MIN_MAX_WAIT_SECONDS:g}..{MAX_MAX_WAIT_SECONDS:g}")
        if not MIN_POLL_SECONDS <= self.poll_seconds <= MAX_POLL_SECONDS:
            raise ValueError(f"{POLL_ENV} must be {MIN_POLL_SECONDS:g}..{MAX_POLL_SECONDS:g}")
        if not MIN_READY_TTL_SECONDS <= self.ready_ttl_seconds <= MAX_READY_TTL_SECONDS:
            raise ValueError(f"{READY_TTL_ENV} must be {MIN_READY_TTL_SECONDS:g}..{MAX_READY_TTL_SECONDS:g}")
        if not isinstance(self.proactive, bool):
            raise ValueError(f"{PROACTIVE_ENV} must be true or false")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LibraryModelWaitSettings":
        env = os.environ if environ is None else environ

        def flag(name: str) -> bool:
            raw = (env.get(name) or "true").strip().lower()
            if raw not in {"true", "false"}:
                raise ValueError(f"{name} must be true or false")
            return raw == "true"

        def number(name: str, default: float) -> float:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f"{name} must be a number") from None

        return cls(
            enabled=flag(ENABLED_ENV),
            max_wait_seconds=number(MAX_WAIT_ENV, DEFAULT_MAX_WAIT_SECONDS),
            poll_seconds=number(POLL_ENV, DEFAULT_POLL_SECONDS),
            ready_ttl_seconds=number(READY_TTL_ENV, DEFAULT_READY_TTL_SECONDS),
            proactive=flag(PROACTIVE_ENV),
        )


class ModelWaitGate:
    """Whether the worker may claim work now, after a cold model was seen."""

    def __init__(
        self,
        *,
        probe: ModelReadinessProbe | None,
        settings: LibraryModelWaitSettings = LibraryModelWaitSettings(),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe if settings.enabled else None
        self._settings = settings
        self._clock = clock
        self._deadline: float | None = None
        self._next_probe = 0.0
        #: False after a wait ran out: the model is broken, not booting.
        self._refunds_allowed = True
        # Proactive gate state (C1).
        self._ready_at: float | None = None
        self._proactive_deadline: float | None = None
        self._proactive_gave_up = False

    @property
    def waiting(self) -> bool:
        return self._deadline is not None

    def cold_start_seen(self) -> bool:
        """A job met a cold model: close the gate; whether its attempt is refunded."""

        if self._probe is None or not self._refunds_allowed:
            return False
        self._ready_at = None
        if self._deadline is None:
            now = self._clock()
            self._deadline = now + self._settings.max_wait_seconds
            self._next_probe = now
            LOGGER.info("library_model_wait outcome=waiting max_seconds=%g", self._settings.max_wait_seconds)
        return True

    def may_claim(self) -> bool:
        """``True`` unless the gate is closed and the model is still not ready."""

        if self._deadline is None or self._probe is None:
            return True
        now = self._clock()
        if now >= self._deadline:
            self._open(refunds_allowed=False, outcome="gave_up")
            return True
        if now < self._next_probe:
            return False
        self._next_probe = now + self._settings.poll_seconds
        if self._probe() == "ready":
            self._open(refunds_allowed=True, outcome="ready")
            return True
        return False

    def gpu_claim_allowed(self, has_due_gpu_job: Callable[[], bool]) -> bool:
        """May an ``index``/``reindex`` job be claimed now (proactive gate, C1)?

        ``True`` while the last verified ``ready`` is fresher than the TTL, or
        after the bounded wait ran out.  Otherwise ``has_due_gpu_job`` decides:
        with no GPU job due nothing is probed (the probe wakes the GPU) and the
        answer is ``False`` (there is nothing to claim); with one due, the
        gateway is probed at most every ``poll_seconds`` until a verified
        ``ready``.  Without a probe, or when disabled, it is always ``True``.
        """

        if self._probe is None or not self._settings.proactive:
            return True
        now = self._clock()
        if self._proactive_gave_up:
            return True
        if self._ready_at is not None and now - self._ready_at < self._settings.ready_ttl_seconds:
            return True
        if not has_due_gpu_job():
            self._proactive_deadline = None
            return False
        if self._proactive_deadline is None:
            self._proactive_deadline = now + self._settings.max_wait_seconds
            self._next_probe = now
            LOGGER.info("library_model_wait outcome=proactive_waiting max_seconds=%g", self._settings.max_wait_seconds)
        if now >= self._proactive_deadline:
            self._proactive_deadline = None
            self._proactive_gave_up = True
            self._refunds_allowed = False
            LOGGER.info("library_model_wait outcome=proactive_gave_up")
            return True
        if now < self._next_probe:
            return False
        self._next_probe = now + self._settings.poll_seconds
        if self._probe() == "ready":
            self._ready_at = now
            self._proactive_deadline = None
            LOGGER.info("library_model_wait outcome=proactive_ready")
            return True
        return False

    def model_proven_ready(self) -> None:
        """An embedding succeeded: the model works, so a later cold start is refunded again."""

        self._refunds_allowed = True
        self._proactive_gave_up = False
        self._ready_at = self._clock()

    def _open(self, *, refunds_allowed: bool, outcome: str) -> None:
        self._deadline = None
        self._refunds_allowed = refunds_allowed
        if outcome == "ready":
            self._ready_at = self._clock()
        LOGGER.info("library_model_wait outcome=%s", outcome)
