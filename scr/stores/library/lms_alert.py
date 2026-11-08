"""Optional operator alert when an LMS sync fails (release 2026-11-08, C2).

The worker logs ``lms_sync_failed`` at error level either way.  This module is
the *port* for the extra, optional message: ``LmsSyncAlertSink`` is what the
worker calls, the composition root fills it (a Raven DM adapter lives in
``scr/integrations/lms_sync_alert.py``), and ``ThrottledLmsSyncAlert`` keeps a
failing sync from sending more than one message per
``RAG_LMS_SYNC_ALERT_MIN_INTERVAL_SECONDS``.

Locked by default: ``RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL`` empty means no sink.
The text is fixed and carries only the closed failure code -- never content.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import os
import time
from typing import Protocol

__all__ = [
    "LMS_SYNC_ALERT_TEXT",
    "LmsSyncAlertSettings",
    "LmsSyncAlertSink",
    "ThrottledLmsSyncAlert",
]

LOGGER = logging.getLogger("raven.library.lms_alert")

CHANNEL_ENV = "RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL"
MIN_INTERVAL_ENV = "RAG_LMS_SYNC_ALERT_MIN_INTERVAL_SECONDS"
DEFAULT_MIN_INTERVAL_SECONDS = 3_600
MIN_MIN_INTERVAL_SECONDS, MAX_MIN_INTERVAL_SECONDS = 60, 86_400

#: Fixed text; ``{code}`` is one of the closed ``LMS_SYNC_FAILURE_CODES``-style codes.
LMS_SYNC_ALERT_TEXT = "تنبيه: فشلت مزامنة الـLMS (الكود: {code}). راجع سجل library-worker (lms_sync_failed)."


class LmsSyncAlertSink(Protocol):
    """Deliver one alert for a failed sync; may raise (the caller never lets it out)."""

    def __call__(self, failure_code: str) -> None: ...


@dataclass(frozen=True, slots=True)
class LmsSyncAlertSettings:
    channel: str = ""
    min_interval_seconds: int = DEFAULT_MIN_INTERVAL_SECONDS

    def __post_init__(self) -> None:
        if not isinstance(self.channel, str) or self.channel != self.channel.strip() or len(self.channel) > 140:
            raise ValueError(f"{CHANNEL_ENV} must be a Raven channel id or empty")
        if (
            isinstance(self.min_interval_seconds, bool) or not isinstance(self.min_interval_seconds, int)
            or not MIN_MIN_INTERVAL_SECONDS <= self.min_interval_seconds <= MAX_MIN_INTERVAL_SECONDS
        ):
            raise ValueError(f"{MIN_INTERVAL_ENV} must be {MIN_MIN_INTERVAL_SECONDS}..{MAX_MIN_INTERVAL_SECONDS}")

    @property
    def enabled(self) -> bool:
        return bool(self.channel)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LmsSyncAlertSettings":
        env = os.environ if environ is None else environ
        raw = (env.get(MIN_INTERVAL_ENV) or "").strip()
        try:
            interval = int(raw) if raw else DEFAULT_MIN_INTERVAL_SECONDS
        except ValueError:
            raise ValueError(f"{MIN_INTERVAL_ENV} must be a whole number") from None
        return cls(channel=(env.get(CHANNEL_ENV) or "").strip(), min_interval_seconds=interval)


class ThrottledLmsSyncAlert:
    """At most one alert per interval; a delivery error is logged, never raised."""

    def __init__(
        self, deliver: Callable[[str], None], *, min_interval_seconds: int, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._deliver = deliver
        self._interval = min_interval_seconds
        self._clock = clock
        self._last_sent: float | None = None

    def __call__(self, failure_code: str) -> None:
        now = self._clock()
        if self._last_sent is not None and now - self._last_sent < self._interval:
            return
        # Spent even when delivery fails: a broken channel must not be hammered.
        self._last_sent = now
        try:
            self._deliver(failure_code)
        except Exception as error:  # noqa: BLE001 - an alert never fails the worker
            LOGGER.warning("lms_sync_alert outcome=delivery_failed error_type=%s", type(error).__name__)
