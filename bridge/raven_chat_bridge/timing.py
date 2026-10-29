"""Safe, low-volume timing records for the Raven bridge."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from time import perf_counter

_LOGGER_NAME = "raven_chat_bridge.timing"
_MAX_IDENTIFIER_LENGTH = 255


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_identifier(value: str | None, maximum: int = _MAX_IDENTIFIER_LENGTH) -> str | None:
    if not isinstance(value, str) or not value or len(value) > maximum:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    return value


def _safe_label(value: str) -> str:
    if not value or len(value) > 64 or not value.replace("_", "").replace("-", "").isalnum():
        raise ValueError("timing label is invalid")
    return value


def _logger() -> logging.Logger:
    """Return an INFO logger that works in Bench workers without global setup."""
    logger = logging.getLogger(_LOGGER_NAME)
    if not any(getattr(handler, "_raven_bridge_timing", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._raven_bridge_timing = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _emit(payload: dict[str, object]) -> None:
    _logger().info("raven_bridge_timing %s", json.dumps(payload, separators=(",", ":"), sort_keys=True))


@dataclass(frozen=True, slots=True)
class BridgeTiming:
    """One trusted bridge-stage start with repeatable, sanitized observations."""

    started_at_utc: str
    started_monotonic: float
    job_id: str | None = None
    source_id: str | None = None

    @classmethod
    def start(cls, *, job_id: str | None = None, source_id: str | None = None) -> "BridgeTiming":
        return cls(
            started_at_utc=_utc_now(),
            started_monotonic=perf_counter(),
            job_id=_safe_identifier(job_id, 64),
            source_id=_safe_identifier(source_id),
        )

    def record(self, *, stage: str, status: str, elapsed_field: str = "duration_ms") -> None:
        payload: dict[str, object] = {
            "stage": _safe_label(stage),
            "status": _safe_label(status),
            "started_at_utc": self.started_at_utc,
            "ended_at_utc": _utc_now(),
            _safe_label(elapsed_field): round((perf_counter() - self.started_monotonic) * 1000),
        }
        if self.job_id is not None:
            payload["job_id"] = self.job_id
        if self.source_id is not None:
            payload["source_id"] = self.source_id
        try:
            _emit(payload)
        except Exception:
            # Observability must never turn a valid Raven UI save into a 500.
            return
