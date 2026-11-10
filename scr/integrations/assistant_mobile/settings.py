"""Typed settings of the mobile assistant API (WS3), read once at startup.

=========================================  ========  ======================================
Variable                                   Default   Meaning
=========================================  ========  ======================================
``ASSISTANT_MOBILE_API_ENABLED``           false     mount the ``/v1/assistant`` routes
``ASSISTANT_MOBILE_GROUNDED_ENABLED``      true      ``GET /v1/assistant/status`` answers
                                                     ``assistant_grounded``: the app shows the
                                                     assistant screen only when true
``ASSISTANT_SYNC_WAIT_SECONDS``            20        how long ``ask`` waits for the answer
``ASSISTANT_SYNC_POLL_SECONDS``            0.5       the first re-read of that wait
``ASSISTANT_SYNC_POLL_BACKOFF``            2.0       each later re-read waits this many times
                                                     longer (1..4; capacity review 2026-11-09,
                                                     B10: 3500 held asks re-read the job twice a
                                                     second each)
``ASSISTANT_SYNC_POLL_MAX_SECONDS``        2.0       the longest wait between re-reads (0.05..10)
``ASSISTANT_TURN_WAIT_MAX_SECONDS``        20        the longest ``GET /v1/assistant/turns/{id}?wait=``
                                                     long-poll (0..60; a larger ``wait`` is cut to it,
                                                     0 turns the long-poll off)
``ASSISTANT_MOBILE_POLL_AFTER_SECONDS``    3         ``Retry-After`` on a ``request_in_progress``
                                                     answer: when the app reads the turn again
                                                     (1..60)
``ASSISTANT_MOBILE_RETRY_JITTER_SECONDS``  5         a random 0..N seconds added to every
                                                     ``Retry-After`` (0..60), so a refused burst
                                                     does not come back in the same second
``RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW``    10        new questions per student per window, Raven
                                                     and mobile together (R5, 2026-11-05;
                                                     ``scr/shared/question_rate_limit.py``; the
                                                     old ``ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW``
                                                     is read when it is unset)
``RAVEN_STUDENT_RATE_WINDOW_SECONDS``      300       the window (fallback
                                                     ``ASSISTANT_MOBILE_RATE_WINDOW_SECONDS``)
``ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS``   300       positive token-check cache, 0..3600 (0 = off);
                                                     an entry never outlives the token's ``exp``
``ASSISTANT_MOBILE_TOKEN_NEGATIVE_CACHE_SECONDS`` 30 a refused token is refused again without
                                                     asking Frappe, 0..3600 (0 = off)
``ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS``    eye_college_mobile  comma list of OAuth clients whose
                                                     tokens are accepted (never empty)
``ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE`` 20       failed token checks per client address per
                                                     minute before HTTP 429, 1..10000
``ASSISTANT_MOBILE_CLIENT_IP_HEADER``      (empty)   trusted proxy header naming the client
                                                     address; empty = the socket peer
``ASSISTANT_MOBILE_CLIENT_IP_TRUSTED_HOPS`` 1        trusted proxies that append to that header
                                                     (1..8); the client is that many entries from
                                                     the right (``scr/shared/client_ip.py``)
``ASSISTANT_MOBILE_TIME_ZONE``             UTC       zone of ``server_time``/``created_at``
``ASSISTANT_MOBILE_FILES_ENABLED``         true      ``/v1/assistant/files``: a student uploads,
                                                     lists and deletes their own course files
``ASSISTANT_MOBILE_MAX_FILES_PER_UPLOAD``  5         files one upload request may carry, 1..20
``ASSISTANT_MOBILE_FILE_MAX_BYTES``        50 MiB    one uploaded file, 1 byte..600 MiB (the
                                                     library's ``MAX_UPLOAD_BYTES`` still applies)
``ASSISTANT_MOBILE_IMAGE_MAX_AGE_SECONDS`` 3600     how long a question's image may wait in Redis
                                                     for its answer (600..86400; it is deleted as
                                                     soon as the answer is stored)
``QUESTION_MAX_IMAGES``                    4         images one question may carry (1..4, the
                                                     model's multi-view ceiling)
``ASSISTANT_MOBILE_DEV_TOKEN_SITE``        (empty)   local backend only (``LIBRARY_IDENTITY_SOURCE=
                                                     dev_static``): check real mobile tokens against
                                                     this https site; enrolments stay local
=========================================  ========  ======================================

The token-check settings (allowed clients, negative cache, failed-check
budget, client-address header) are shared by the ``/v1/chats*``
``frappe_bearer`` mode, which owns only its positive cache window
(``CHAT_API_BEARER_TOKEN_CACHE_SECONDS``).

The flag is strict (``true``/``false``; blank is the default; anything else
refuses startup), every number is range-checked, and the zone must be an IANA
name.  Nothing is read after ``from_environment``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, tzinfo
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scr.shared.env_flags import strict_boolean
from scr.shared.question_rate_limit import QuestionRateLimitSettings
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.client_ip import MAX_TRUSTED_HOPS

__all__ = ["ASSISTANT_MOBILE_API_VARIABLE", "AssistantMobileSettings", "DEFAULT_ALLOWED_CLIENT_IDS"]

ASSISTANT_MOBILE_API_VARIABLE = "ASSISTANT_MOBILE_API_ENABLED"
DEFAULT_ALLOWED_CLIENT_IDS: tuple[str, ...] = ("eye_college_mobile",)
_CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,140}$")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _https_origin(value: str) -> bool:
    parts = urlsplit(value)
    return (
        parts.scheme == "https" and bool(parts.hostname) and parts.path in {"", "/"}
        and not (parts.query or parts.fragment or parts.username or parts.password)
    )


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


def _client_ids(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return DEFAULT_ALLOWED_CLIENT_IDS
    items = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    if not items:
        raise RuntimeError("ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS must name at least one client id")
    return items


@dataclass(frozen=True, slots=True)
class AssistantMobileSettings:
    enabled: bool = False
    grounded_enabled: bool = True
    sync_wait_seconds: float = 20.0
    poll_interval_seconds: float = 0.5
    poll_backoff: float = 2.0
    poll_max_seconds: float = 2.0
    turn_wait_max_seconds: float = 20.0
    poll_after_seconds: int = 3
    retry_jitter_seconds: int = 5
    rate_limit_per_window: int = 10
    rate_window_seconds: int = 300
    token_cache_seconds: int = 300
    token_negative_cache_seconds: int = 30
    allowed_client_ids: tuple[str, ...] = DEFAULT_ALLOWED_CLIENT_IDS
    failed_auth_per_minute: int = 20
    client_ip_header: str = ""
    client_ip_trusted_hops: int = 1
    time_zone: str = "UTC"
    #: ``""`` = the dev token (``token --user``); an https origin = real tokens (dev_static only).
    dev_token_site: str = ""
    files_enabled: bool = True
    max_files_per_upload: int = 5
    file_max_bytes: int = 50 * 1024 * 1024
    image_max_age_seconds: int = 3600
    max_images: int = MAX_QUESTION_IMAGES

    def __post_init__(self) -> None:
        if not self.allowed_client_ids or not all(
            isinstance(item, str) and _CLIENT_ID.fullmatch(item) for item in self.allowed_client_ids
        ):
            raise RuntimeError("ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS must be a non-empty comma list of client ids")
        if self.client_ip_header and not _HEADER_NAME.fullmatch(self.client_ip_header):
            raise RuntimeError("ASSISTANT_MOBILE_CLIENT_IP_HEADER must be an HTTP header name")
        if (
            isinstance(self.client_ip_trusted_hops, bool)
            or not isinstance(self.client_ip_trusted_hops, int)
            or not 1 <= self.client_ip_trusted_hops <= MAX_TRUSTED_HOPS
        ):
            raise RuntimeError(f"ASSISTANT_MOBILE_CLIENT_IP_TRUSTED_HOPS must be between 1 and {MAX_TRUSTED_HOPS}")
        if self.dev_token_site and not _https_origin(self.dev_token_site):
            raise RuntimeError("ASSISTANT_MOBILE_DEV_TOKEN_SITE must be an https origin")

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
        rate_limit = QuestionRateLimitSettings.from_environment(env)
        return cls(
            enabled=strict_boolean(ASSISTANT_MOBILE_API_VARIABLE, env.get(ASSISTANT_MOBILE_API_VARIABLE), default=False),
            grounded_enabled=strict_boolean(
                "ASSISTANT_MOBILE_GROUNDED_ENABLED", env.get("ASSISTANT_MOBILE_GROUNDED_ENABLED"), default=True
            ),
            sync_wait_seconds=float(_number(env, "ASSISTANT_SYNC_WAIT_SECONDS", 20.0, 0.0, 60.0, integer=False)),
            poll_interval_seconds=float(_number(env, "ASSISTANT_SYNC_POLL_SECONDS", 0.5, 0.05, 5.0, integer=False)),
            poll_backoff=float(_number(env, "ASSISTANT_SYNC_POLL_BACKOFF", 2.0, 1.0, 4.0, integer=False)),
            poll_max_seconds=float(_number(env, "ASSISTANT_SYNC_POLL_MAX_SECONDS", 2.0, 0.05, 10.0, integer=False)),
            turn_wait_max_seconds=float(
                _number(env, "ASSISTANT_TURN_WAIT_MAX_SECONDS", 20.0, 0.0, 60.0, integer=False)
            ),
            poll_after_seconds=int(_number(env, "ASSISTANT_MOBILE_POLL_AFTER_SECONDS", 3, 1, 60, integer=True)),
            retry_jitter_seconds=int(_number(env, "ASSISTANT_MOBILE_RETRY_JITTER_SECONDS", 5, 0, 60, integer=True)),
            rate_limit_per_window=rate_limit.limit_per_window,
            rate_window_seconds=rate_limit.window_seconds,
            token_cache_seconds=int(_number(env, "ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS", 300, 0, 3_600, integer=True)),
            token_negative_cache_seconds=int(
                _number(env, "ASSISTANT_MOBILE_TOKEN_NEGATIVE_CACHE_SECONDS", 30, 0, 3_600, integer=True)
            ),
            allowed_client_ids=_client_ids(env.get("ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS")),
            failed_auth_per_minute=int(
                _number(env, "ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE", 20, 1, 10_000, integer=True)
            ),
            client_ip_header=(env.get("ASSISTANT_MOBILE_CLIENT_IP_HEADER") or "").strip().lower(),
            client_ip_trusted_hops=int(
                _number(env, "ASSISTANT_MOBILE_CLIENT_IP_TRUSTED_HOPS", 1, 1, MAX_TRUSTED_HOPS, integer=True)
            ),
            time_zone=zone,
            dev_token_site=(env.get("ASSISTANT_MOBILE_DEV_TOKEN_SITE") or "").strip().rstrip("/"),
            files_enabled=strict_boolean(
                "ASSISTANT_MOBILE_FILES_ENABLED", env.get("ASSISTANT_MOBILE_FILES_ENABLED"), default=True
            ),
            max_images=int(_number(env, "QUESTION_MAX_IMAGES", MAX_QUESTION_IMAGES, 1, MAX_QUESTION_IMAGES, integer=True)),
            image_max_age_seconds=int(
                _number(env, "ASSISTANT_MOBILE_IMAGE_MAX_AGE_SECONDS", 3600, 600, 86_400, integer=True)
            ),
            max_files_per_upload=int(_number(env, "ASSISTANT_MOBILE_MAX_FILES_PER_UPLOAD", 5, 1, 20, integer=True)),
            file_max_bytes=int(
                _number(env, "ASSISTANT_MOBILE_FILE_MAX_BYTES", 50 * 1024 * 1024, 1, 600 * 1024 * 1024, integer=True)
            ),
        )
