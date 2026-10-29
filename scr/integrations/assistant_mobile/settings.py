"""Typed settings of the mobile assistant API (WS3), read once at startup.

=========================================  ========  ======================================
Variable                                   Default   Meaning
=========================================  ========  ======================================
``ASSISTANT_MOBILE_API_ENABLED``           false     mount the three ``/v1/assistant`` routes
``ASSISTANT_SYNC_WAIT_SECONDS``            20        how long ``ask`` waits for the answer
``ASSISTANT_SYNC_POLL_SECONDS``            0.5       how often that wait re-reads the job
``ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW`` 10        new questions per student per window
``ASSISTANT_MOBILE_RATE_WINDOW_SECONDS``   600       the window
``ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS``   60        bearer-token check cache (0 = off)
``ASSISTANT_MOBILE_TIME_ZONE``             UTC       zone of ``server_time``/``created_at``
=========================================  ========  ======================================

The flag is strict (``true``/``false``; blank is the default; anything else
refuses startup), every number is range-checked, and the zone must be an IANA
name.  Nothing is read after ``from_environment``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scr.shared.env_flags import strict_boolean

__all__ = ["ASSISTANT_MOBILE_API_VARIABLE", "AssistantMobileSettings"]

ASSISTANT_MOBILE_API_VARIABLE = "ASSISTANT_MOBILE_API_ENABLED"


def _number(env: Mapping[str, str], name: str, default: float, low: float, high: float, *, integer: bool) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip()) if integer else float(raw.strip())
    except ValueError:
        raise RuntimeError(f"{name} must be a number") from None
    if not low <= value <= high:
        raise RuntimeError(f"{name} must be between {low} and {high}")
    return value


@dataclass(frozen=True, slots=True)
class AssistantMobileSettings:
    enabled: bool = False
    sync_wait_seconds: float = 20.0
    poll_interval_seconds: float = 0.5
    rate_limit_per_window: int = 10
    rate_window_seconds: int = 600
    token_cache_seconds: int = 60
    time_zone: str = "UTC"

    @property
    def zone(self) -> tzinfo:
        return UTC if self.time_zone == "UTC" else ZoneInfo(self.time_zone)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "AssistantMobileSettings":
        env = os.environ if environ is None else environ
        zone = (env.get("ASSISTANT_MOBILE_TIME_ZONE") or "").strip() or "UTC"
        if zone != "UTC":
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError):
                raise RuntimeError("ASSISTANT_MOBILE_TIME_ZONE must be an IANA time zone") from None
        return cls(
            enabled=strict_boolean(ASSISTANT_MOBILE_API_VARIABLE, env.get(ASSISTANT_MOBILE_API_VARIABLE), default=False),
            sync_wait_seconds=float(_number(env, "ASSISTANT_SYNC_WAIT_SECONDS", 20.0, 0.0, 60.0, integer=False)),
            poll_interval_seconds=float(_number(env, "ASSISTANT_SYNC_POLL_SECONDS", 0.5, 0.05, 5.0, integer=False)),
            rate_limit_per_window=int(_number(env, "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW", 10, 1, 1000, integer=True)),
            rate_window_seconds=int(_number(env, "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS", 600, 1, 86_400, integer=True)),
            token_cache_seconds=int(_number(env, "ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS", 60, 0, 3_600, integer=True)),
            time_zone=zone,
        )
