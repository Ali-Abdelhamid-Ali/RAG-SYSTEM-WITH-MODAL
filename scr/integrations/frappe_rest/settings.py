"""Typed settings of the direct Frappe/Raven REST integration (WS1).

Every value is read once, at the edge, by ``from_environment`` and then passed
in.  Nothing below this module reads ``os.environ``.  Credentials are never
environment values: the two ``*_KEY_FILE`` settings name files that hold
``api_key:api_secret``, and only ``credentials.load_api_credential`` opens
them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "DEFAULT_PLACEHOLDER_TEXT",
    "RAVEN_INTEGRATION_MODES",
    "FrappeRestSettings",
    "FrappeRestSettingsError",
    "RavenIntegrationMode",
    "RavenIntegrationSettings",
]

#: How the backend reaches Raven/Frappe.  ``legacy_bridge`` is the signed
#: bridge app that was deleted on 2026-10-29 (its client code is kept);
#: ``rest`` is the standard Frappe REST API under API-key accounts.
RavenIntegrationMode = Literal["legacy_bridge", "rest"]
RAVEN_INTEGRATION_MODES: tuple[str, ...] = get_args(RavenIntegrationMode)
#: WS1 keeps the old adapters as the default so the current behaviour holds.
DEFAULT_RAVEN_INTEGRATION_MODE: RavenIntegrationMode = "legacy_bridge"

#: The text of the reply the assistant posts before the final answer (WS2).
DEFAULT_PLACEHOLDER_TEXT = "⏳ بجهّز الإجابة…"

_ENV_MODE = "RAVEN_INTEGRATION_MODE"


class FrappeRestSettingsError(ValueError):
    """A setting is missing or invalid.  The message names the variable only."""


@dataclass(frozen=True, slots=True)
class RavenIntegrationSettings:
    """Which adapter family the composition root wires."""

    mode: RavenIntegrationMode = DEFAULT_RAVEN_INTEGRATION_MODE

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "RavenIntegrationSettings":
        env = os.environ if environ is None else environ
        raw = env.get(_ENV_MODE, "").strip()
        if not raw:
            return cls()
        if raw not in RAVEN_INTEGRATION_MODES:
            raise FrappeRestSettingsError(f"{_ENV_MODE} must be one of {', '.join(RAVEN_INTEGRATION_MODES)}")
        return cls(mode=raw)  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class _Bound:
    env: str
    default: float
    minimum: float
    maximum: float
    integer: bool = False
    minimum_inclusive: bool = True


# One table: the variable name, default and allowed range of every number.
_NUMBERS: dict[str, _Bound] = {
    "connect_timeout_seconds": _Bound("FRAPPE_REST_CONNECT_TIMEOUT_SECONDS", 5.0, 0.0, 60.0, minimum_inclusive=False),
    "request_timeout_seconds": _Bound("FRAPPE_REST_REQUEST_TIMEOUT_SECONDS", 15.0, 0.0, 120.0, minimum_inclusive=False),
    "pool_size": _Bound("FRAPPE_REST_POOL_SIZE", 10, 1, 100, integer=True),
    "max_retries": _Bound("FRAPPE_REST_MAX_RETRIES", 2, 0, 5, integer=True),
    "backoff_seconds": _Bound("FRAPPE_REST_BACKOFF_SECONDS", 0.5, 0.0, 10.0),
    "backoff_max_seconds": _Bound("FRAPPE_REST_BACKOFF_MAX_SECONDS", 5.0, 0.0, 60.0),
    "circuit_failure_threshold": _Bound("FRAPPE_REST_CIRCUIT_FAILURE_THRESHOLD", 5, 1, 100, integer=True),
    "circuit_reset_seconds": _Bound("FRAPPE_REST_CIRCUIT_RESET_SECONDS", 30.0, 1.0, 600.0),
    "identity_cache_seconds": _Bound("FRAPPE_REST_IDENTITY_CACHE_SECONDS", 60.0, 0.0, 3600.0),
    "identity_cache_entries": _Bound("FRAPPE_REST_IDENTITY_CACHE_ENTRIES", 512, 1, 100_000, integer=True),
    "max_file_bytes": _Bound("FRAPPE_REST_MAX_FILE_BYTES", 10 * 1024 * 1024, 1, 50 * 1024 * 1024, integer=True),
    "max_response_bytes": _Bound("FRAPPE_REST_MAX_RESPONSE_BYTES", 8 * 1024 * 1024, 64 * 1024, 32 * 1024 * 1024, integer=True),
}


@dataclass(frozen=True, slots=True)
class FrappeRestSettings:
    """Deployment configuration of the Frappe REST client and its adapters."""

    base_url: str
    assistant_key_file: Path
    service_key_file: Path
    assistant_user: str
    site_timezone: str = "UTC"
    placeholder_text: str = DEFAULT_PLACEHOLDER_TEXT
    connect_timeout_seconds: float = 5.0
    request_timeout_seconds: float = 15.0
    pool_size: int = 10
    max_retries: int = 2
    backoff_seconds: float = 0.5
    backoff_max_seconds: float = 5.0
    circuit_failure_threshold: int = 5
    circuit_reset_seconds: float = 30.0
    identity_cache_seconds: float = 60.0
    identity_cache_entries: int = 512
    max_file_bytes: int = 10 * 1024 * 1024
    max_response_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _base_url(self.base_url))
        object.__setattr__(self, "assistant_key_file", _key_file(self.assistant_key_file, "FRAPPE_REST_ASSISTANT_KEY_FILE"))
        object.__setattr__(self, "service_key_file", _key_file(self.service_key_file, "FRAPPE_REST_SERVICE_KEY_FILE"))
        object.__setattr__(self, "assistant_user", _user(self.assistant_user))
        _timezone(self.site_timezone)
        if not isinstance(self.placeholder_text, str) or not self.placeholder_text.strip() or len(self.placeholder_text) > 500:
            raise FrappeRestSettingsError("FRAPPE_REST_PLACEHOLDER_TEXT must be 1..500 characters")
        for field_name, bound in _NUMBERS.items():
            _check_number(getattr(self, field_name), bound)
        if self.backoff_max_seconds < self.backoff_seconds:
            raise FrappeRestSettingsError("FRAPPE_REST_BACKOFF_MAX_SECONDS must not be below FRAPPE_REST_BACKOFF_SECONDS")

    @property
    def zone(self) -> ZoneInfo:
        return _timezone(self.site_timezone)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "FrappeRestSettings":
        env = os.environ if environ is None else environ
        numbers = {
            field_name: _parse_number(env.get(bound.env), bound)
            for field_name, bound in _NUMBERS.items()
        }
        return cls(
            base_url=_required(env, "FRAPPE_REST_BASE_URL"),
            assistant_key_file=Path(_required(env, "FRAPPE_REST_ASSISTANT_KEY_FILE")),
            service_key_file=Path(_required(env, "FRAPPE_REST_SERVICE_KEY_FILE")),
            assistant_user=_required(env, "FRAPPE_REST_ASSISTANT_USER"),
            site_timezone=(env.get("FRAPPE_REST_SITE_TIMEZONE") or "UTC").strip(),
            placeholder_text=env.get("FRAPPE_REST_PLACEHOLDER_TEXT") or DEFAULT_PLACEHOLDER_TEXT,
            **numbers,
        )


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise FrappeRestSettingsError(f"{name} is required in rest mode")
    return value


def _base_url(value: object) -> str:
    name = "FRAPPE_REST_BASE_URL"
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 33 for c in value.strip()):
        raise FrappeRestSettingsError(f"{name} is invalid")
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise FrappeRestSettingsError(f"{name} must be an http(s) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise FrappeRestSettingsError(f"{name} must carry no credentials, query or fragment")
    try:
        _ = parsed.port
    except ValueError:
        raise FrappeRestSettingsError(f"{name} has an invalid port") from None
    return value.strip().rstrip("/")


def _key_file(value: object, name: str) -> Path:
    path = Path(value) if isinstance(value, (str, Path)) else None
    if path is None or not str(path) or not path.is_absolute():
        raise FrappeRestSettingsError(f"{name} must be an absolute file path")
    return path


def _user(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 140
        or any(ord(c) < 32 or c.isspace() for c in value)
    ):
        raise FrappeRestSettingsError("FRAPPE_REST_ASSISTANT_USER is invalid")
    return value


def _timezone(value: object) -> ZoneInfo:
    try:
        if not isinstance(value, str) or not value:
            raise ValueError
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise FrappeRestSettingsError("FRAPPE_REST_SITE_TIMEZONE must be an IANA time zone") from None


def _parse_number(raw: str | None, bound: _Bound) -> float | int:
    if raw is None or not raw.strip():
        return int(bound.default) if bound.integer else float(bound.default)
    try:
        return int(raw.strip(), 10) if bound.integer else float(raw.strip())
    except ValueError:
        raise FrappeRestSettingsError(f"{bound.env} must be a number") from None


def _check_number(value: object, bound: _Bound) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise FrappeRestSettingsError(f"{bound.env} must be a number")
    if bound.integer and not isinstance(value, int):
        raise FrappeRestSettingsError(f"{bound.env} must be an integer")
    low_ok = value >= bound.minimum if bound.minimum_inclusive else value > bound.minimum
    if not low_ok or value > bound.maximum or value != value:
        raise FrappeRestSettingsError(f"{bound.env} is out of range")
