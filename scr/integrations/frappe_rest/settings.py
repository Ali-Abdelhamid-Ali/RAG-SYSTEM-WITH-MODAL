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
    "DEFAULT_COLD_START_TEXT",
    "DEFAULT_SUPERSEDED_TEXT",
    "RAVEN_INTEGRATION_MODES",
    "FrappeRestSettings",
    "FrappeRestSettingsError",
    "LmsChangePollSettings",
    "LmsRestReaderSettings",
    "RavenInboxSettings",
    "RavenIntegrationMode",
    "RavenIntegrationSettings",
]

#: How the backend reaches Raven/Frappe.  ``legacy_bridge`` is the signed
#: bridge app that was deleted on 2026-10-29 (its client code is kept);
#: ``rest`` is the standard Frappe REST API under API-key accounts.
RavenIntegrationMode = Literal["legacy_bridge", "rest"]
RAVEN_INTEGRATION_MODES: tuple[str, ...] = get_args(RavenIntegrationMode)
#: WS4 (2026-10-29): ``rest`` is the default.  The bridge is deleted, so the
#: old adapters are reachable only with an explicit ``legacy_bridge``.
DEFAULT_RAVEN_INTEGRATION_MODE: RavenIntegrationMode = "rest"

#: The text of the reply the assistant posts before the final answer (WS2).
DEFAULT_PLACEHOLDER_TEXT = "⏳ بجهّز الإجابة…"
#: What a placeholder becomes when its question was edited or deleted before
#: the answer was delivered (WS2): the answer goes to the new revision.
#: The reply to an answer that ended with no notice (2026-11-05: the old text,
#: "the question was edited or deleted", reached a student who had edited
#: nothing; the job had failed with ``native_source_stale``).  It no longer
#: claims a cause the service cannot know.
DEFAULT_SUPERSEDED_TEXT = "مقدرتش أجهز إجابة على الرسالة دي. لو كنت عدّلتها أو مسحتها فده طبيعي؛ غير كده ابعت سؤالك تاني."
#: B3 (2026-11-05): what the "⏳" becomes while the answer waits for the
#: GPU to wake (scale to zero: a cold start of up to about five minutes).
DEFAULT_COLD_START_TEXT = "⏳ الموديل بيصحى، ممكن ياخد لحد 5 دقايق…"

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
    # Plan 2026-11-10 (phase 3.2): a "live" read younger than this is reused.
    # The dispatcher read the same identity at preflight and again at prepare,
    # plus three lesson reads: 7-9 Frappe calls per question.  15 s keeps a
    # revocation effective within one question's time; 0 restores every read live.
    "fresh_identity_seconds": _Bound("FRAPPE_REST_FRESH_IDENTITY_SECONDS", 15.0, 0.0, 60.0),
    # Plan 2026-11-23, Part 3 (ب)1: a channel proven to be the student's DM with
    # the assistant (or a thread of it) is reused for this long.  One Raven
    # question read the same channel 7 times.  0 (the default) reads it every time.
    "channel_proof_seconds": _Bound("FRAPPE_REST_CHANNEL_PROOF_SECONDS", 0.0, 0.0, 60.0),
    # A chat attachment: the raw question image Raven stores, up to the 25 MiB
    # ``QUESTION_IMAGE_MAX_INPUT_BYTES`` (a DICOM file is far larger than its JPEG).
    "reply_scan_max_pages": _Bound("FRAPPE_REST_REPLY_SCAN_MAX_PAGES", 100, 1, 10000, integer=True),
    "max_file_bytes": _Bound("FRAPPE_REST_MAX_FILE_BYTES", 25 * 1024 * 1024, 1, 50 * 1024 * 1024, integer=True),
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
    fresh_identity_seconds: float = 15.0
    channel_proof_seconds: float = 0.0
    reply_scan_max_pages: int = 100
    max_file_bytes: int = 25 * 1024 * 1024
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


# One table for the inbox poller and reconciler (WS2), like ``_NUMBERS``.
_INBOX_NUMBERS: dict[str, _Bound] = {
    "poll_interval_seconds": _Bound("RAVEN_POLL_INTERVAL_SECONDS", 2.0, 0.0, 60.0, minimum_inclusive=False),
    "page_size": _Bound("RAVEN_POLL_PAGE_SIZE", 50, 1, 500, integer=True),
    "channel_scan_max_pages": _Bound("RAVEN_INBOX_CHANNEL_SCAN_MAX_PAGES", 20, 1, 100, integer=True),
    "settle_seconds": _Bound("RAVEN_POLL_SETTLE_SECONDS", 5.0, 0.0, 300.0),
    "initial_lookback_seconds": _Bound("RAVEN_POLL_INITIAL_LOOKBACK_SECONDS", 300.0, 0.0, 7 * 86_400.0),
    "backoff_max_seconds": _Bound("RAVEN_POLL_BACKOFF_MAX_SECONDS", 60.0, 1.0, 3600.0),
    "lease_seconds": _Bound("RAVEN_POLL_LEASE_SECONDS", 30.0, 5.0, 3600.0),
    "seen_entries": _Bound("RAVEN_POLL_SEEN_ENTRIES", 10_000, 100, 1_000_000, integer=True),
    "reconcile_interval_seconds": _Bound("RAVEN_RECONCILE_INTERVAL_SECONDS", 300.0, 1.0, 86_400.0),
    "reconcile_lookback_seconds": _Bound("RAVEN_RECONCILE_LOOKBACK_SECONDS", 1800.0, 0.0, 7 * 86_400.0),
    "reconcile_grace_seconds": _Bound("RAVEN_RECONCILE_GRACE_SECONDS", 60.0, 0.0, 86_400.0),
    "reconcile_batch_size": _Bound("RAVEN_RECONCILE_BATCH_SIZE", 100, 1, 1000, integer=True),
    # Images one question may carry (2026-11-03).  The ceiling 4 is
    # ``scr.shared.image_type.MAX_QUESTION_IMAGES``, repeated as a literal so
    # this module stays free of first-party imports (a test pins the two).
    "max_images": _Bound("QUESTION_MAX_IMAGES", 4, 1, 4, integer=True),
    # W6 (2026-11-05): a PDF/DOCX/PPTX/PPT/TXT the student sends in the DM goes
    # into their private library.  50 MiB is the library's own upload cap
    # (``MAX_UPLOAD_BYTES``), repeated as a literal for the same reason.
    "file_max_bytes": _Bound("RAVEN_INBOX_FILE_MAX_BYTES", 50 * 1024 * 1024, 1, 50 * 1024 * 1024, integer=True),
    "file_status_poll_seconds": _Bound("RAVEN_INBOX_FILE_STATUS_POLL_SECONDS", 15.0, 1.0, 3600.0),
    "file_max_age_seconds": _Bound("RAVEN_INBOX_FILE_MAX_AGE_SECONDS", 6 * 3600.0, 60.0, 7 * 86_400.0),
    # B9 (release 2026-11-08): files a question may wait for -- the student
    # files sent in the question's own batch (``message_batch_id``).
    "max_batch_files": _Bound("RAVEN_INBOX_MAX_BATCH_FILES", 3, 1, 10, integer=True),
    # B3 (2026-11-05): how often answers waiting for a cold model are looked
    # for, so their "⏳" says the model is waking; 0 turns the notice off.
    "cold_start_check_seconds": _Bound("RAVEN_INBOX_COLD_START_CHECK_SECONDS", 15.0, 0.0, 600.0),
    # Capacity plan 2026-11-09: students handled at once (and channels read at
    # once) in one poll.  Small on purpose: every one is a call to the
    # university's Frappe; it matches FRAPPE_REST_POOL_SIZE's order.
    "concurrency": _Bound("RAVEN_INBOX_CONCURRENCY", 8, 1, 64, integer=True),
}


@dataclass(frozen=True, slots=True)
class RavenInboxSettings:
    """The Raven inbox poller and reconciler (WS2); read once at the edge.

    ``poll_interval_seconds``
        Time between two polls of ``Raven Message`` with the assistant account.
    ``page_size``
        Rows one poll reads; a full page is followed at once by the next.
    ``channel_scan_max_pages``
        Pages per channel per pass (``RAVEN_INBOX_CHANNEL_SCAN_MAX_PAGES``, 20).
        An unfinished scan keeps a durable continuation and pins the global cursor.
    ``settle_seconds``
        The durable cursor never passes ``now - settle_seconds``.  Frappe sets
        ``modified`` before its transaction commits, so a row can become
        visible after a later one; those last seconds are read again on the
        next poll and de-duplicated, never skipped.
    ``initial_lookback_seconds``
        Where a first run starts (no cursor row yet), so an install does not
        answer the whole history.
    ``backoff_max_seconds``
        Ceiling of the exponential backoff while Frappe is unavailable.
    ``lease_seconds``
        The cursor row's lease: only one poller advances it at a time.
    ``seen_entries``
        Size of the in-process de-duplication set of ``(message, revision)``.
    ``reconcile_*``
        Every ``reconcile_interval_seconds`` the reconciler re-reads the last
        ``reconcile_lookback_seconds`` of messages, re-posts the placeholder of
        every open answer job older than ``reconcile_grace_seconds`` and cancels
        the ones whose question was deleted, at most ``reconcile_batch_size``
        jobs per pass.
    ``cold_start_check_seconds`` / ``cold_start_text`` (B3, 2026-11-05)
        Every ``cold_start_check_seconds`` (0 = never) the reconciler looks
        for answers waiting for a cold model (``failure_kind=model_cold_start``)
        and edits their "⏳" to ``cold_start_text``
        (``RAVEN_INBOX_COLD_START_CHECK_SECONDS``, ``RAVEN_INBOX_COLD_START_TEXT``).
    ``file_intake_enabled`` / ``file_*`` (W6, 2026-11-05)
        A PDF/DOCX/PPTX/PPT/TXT file message goes into the student's private
        library in the conversation's chosen course
        (``RAVEN_INBOX_FILE_INTAKE_ENABLED``).  ``file_max_bytes`` bounds the
        download; the "📄" reply is checked at most every
        ``file_status_poll_seconds`` until the file is ready or refused, and
        not at all once the file message is older than ``file_max_age_seconds``.
    ``reply_in_new_thread`` (2026-11-09, owner)
        A new question in the student's DM is answered in a thread the
        assistant opens on it (``raven.api.threads.create_thread``), so every
        question starts a conversation of its own; a command stays in the DM
        and a question inside a thread is answered there
        (``RAVEN_INBOX_REPLY_IN_NEW_THREAD``, default false).
    ``concurrency`` (capacity plan 2026-11-09)
        How many students' new messages one poll handles at once, and how many
        moved channels it reads at once (``RAVEN_INBOX_CONCURRENCY``, 8).  One
        student's messages are always handled in their order.
    """

    enabled: bool = True
    poll_interval_seconds: float = 2.0
    page_size: int = 50
    channel_scan_max_pages: int = 20
    settle_seconds: float = 5.0
    initial_lookback_seconds: float = 300.0
    backoff_max_seconds: float = 60.0
    lease_seconds: float = 30.0
    seen_entries: int = 10_000
    reconcile_interval_seconds: float = 300.0
    reconcile_lookback_seconds: float = 1800.0
    reconcile_grace_seconds: float = 60.0
    reconcile_batch_size: int = 100
    max_images: int = 4
    superseded_text: str = DEFAULT_SUPERSEDED_TEXT
    file_intake_enabled: bool = True
    file_max_bytes: int = 50 * 1024 * 1024
    file_status_poll_seconds: float = 15.0
    file_max_age_seconds: float = 6 * 3600.0
    max_batch_files: int = 3
    cold_start_check_seconds: float = 15.0
    cold_start_text: str = DEFAULT_COLD_START_TEXT
    reply_in_new_thread: bool = False
    #: B1 (2026-11-10): an image sent with no text is a question of its own
    #: (``RAVEN_INBOX_IMAGE_ONLY_QUESTIONS``); off, it is skipped as before.
    image_only_questions: bool = True
    concurrency: int = 8

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise FrappeRestSettingsError("RAVEN_INBOX_ENABLED must be true or false")
        if not isinstance(self.file_intake_enabled, bool):
            raise FrappeRestSettingsError("RAVEN_INBOX_FILE_INTAKE_ENABLED must be true or false")
        if not isinstance(self.reply_in_new_thread, bool):
            raise FrappeRestSettingsError("RAVEN_INBOX_REPLY_IN_NEW_THREAD must be true or false")
        if not isinstance(self.image_only_questions, bool):
            raise FrappeRestSettingsError("RAVEN_INBOX_IMAGE_ONLY_QUESTIONS must be true or false")
        for field_name, bound in _INBOX_NUMBERS.items():
            _check_number(getattr(self, field_name), bound)
        if self.backoff_max_seconds < self.poll_interval_seconds:
            raise FrappeRestSettingsError("RAVEN_POLL_BACKOFF_MAX_SECONDS must not be below RAVEN_POLL_INTERVAL_SECONDS")
        if self.lease_seconds <= self.poll_interval_seconds:
            raise FrappeRestSettingsError("RAVEN_POLL_LEASE_SECONDS must exceed RAVEN_POLL_INTERVAL_SECONDS")
        if not isinstance(self.superseded_text, str) or not self.superseded_text.strip() or len(self.superseded_text) > 500:
            raise FrappeRestSettingsError("RAVEN_INBOX_SUPERSEDED_TEXT must be 1..500 characters")
        if not isinstance(self.cold_start_text, str) or not self.cold_start_text.strip() or len(self.cold_start_text) > 500:
            raise FrappeRestSettingsError("RAVEN_INBOX_COLD_START_TEXT must be 1..500 characters")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "RavenInboxSettings":
        env = os.environ if environ is None else environ
        raw_enabled = (env.get("RAVEN_INBOX_ENABLED") or "true").strip().lower()
        if raw_enabled not in {"true", "false"}:
            raise FrappeRestSettingsError("RAVEN_INBOX_ENABLED must be true or false")
        raw_files = (env.get("RAVEN_INBOX_FILE_INTAKE_ENABLED") or "true").strip().lower()
        if raw_files not in {"true", "false"}:
            raise FrappeRestSettingsError("RAVEN_INBOX_FILE_INTAKE_ENABLED must be true or false")
        raw_threads = (env.get("RAVEN_INBOX_REPLY_IN_NEW_THREAD") or "false").strip().lower()
        if raw_threads not in {"true", "false"}:
            raise FrappeRestSettingsError("RAVEN_INBOX_REPLY_IN_NEW_THREAD must be true or false")
        raw_image_only = (env.get("RAVEN_INBOX_IMAGE_ONLY_QUESTIONS") or "true").strip().lower()
        if raw_image_only not in {"true", "false"}:
            raise FrappeRestSettingsError("RAVEN_INBOX_IMAGE_ONLY_QUESTIONS must be true or false")
        numbers = {
            field_name: _parse_number(env.get(bound.env), bound)
            for field_name, bound in _INBOX_NUMBERS.items()
        }
        return cls(
            enabled=raw_enabled == "true",
            file_intake_enabled=raw_files == "true",
            reply_in_new_thread=raw_threads == "true",
            image_only_questions=raw_image_only == "true",
            superseded_text=env.get("RAVEN_INBOX_SUPERSEDED_TEXT") or DEFAULT_SUPERSEDED_TEXT,
            cold_start_text=env.get("RAVEN_INBOX_COLD_START_TEXT") or DEFAULT_COLD_START_TEXT,
            **numbers,
        )


# -- LMS reads over REST (review-fix-a, 2026-11-01) ---------------------------

#: The ``lms_contract`` file cap (50 MiB), repeated as a literal so this module
#: stays free of first-party imports; ``FrappeRestLmsReader`` also clamps to
#: ``min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES)``.
_LMS_FILE_CAP = 50 * 1024 * 1024

_LMS_READER_NUMBERS: dict[str, _Bound] = {
    "page_size": _Bound("FRAPPE_REST_LMS_PAGE_SIZE", 200, 1, 500, integer=True),
    "max_rows_per_doctype": _Bound("FRAPPE_REST_LMS_MAX_ROWS", 20_000, 1, 1_000_000, integer=True),
    "max_file_bytes": _Bound("FRAPPE_REST_LMS_MAX_FILE_BYTES", _LMS_FILE_CAP, 1, _LMS_FILE_CAP, integer=True),
}


@dataclass(frozen=True, slots=True)
class LmsRestReaderSettings:
    """``FrappeRestLmsReader`` bounds; read once at the edge.

    ``page_size``
        Rows one ``GET /api/resource/<LMS doctype>`` returns (keyset by name).
    ``max_rows_per_doctype``
        A catalogue scan that passes it raises instead of stopping, so a
        truncated catalogue is never read as the deletion of the rest.
    ``max_file_bytes``
        The largest attachment the reader downloads.
    """

    page_size: int = 200
    max_rows_per_doctype: int = 20_000
    max_file_bytes: int = _LMS_FILE_CAP

    def __post_init__(self) -> None:
        for field_name, bound in _LMS_READER_NUMBERS.items():
            _check_number(getattr(self, field_name), bound)

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LmsRestReaderSettings":
        env = os.environ if environ is None else environ
        return cls(**{name: _parse_number(env.get(bound.env), bound) for name, bound in _LMS_READER_NUMBERS.items()})


_LMS_CHANGE_NUMBERS: dict[str, _Bound] = {
    "interval_seconds": _Bound("RAVEN_LMS_CHANGE_POLL_INTERVAL_SECONDS", 60.0, 5.0, 3600.0),
    "lease_seconds": _Bound("RAVEN_LMS_CHANGE_POLL_LEASE_SECONDS", 180.0, 10.0, 7200.0),
    "settle_seconds": _Bound("RAVEN_LMS_CHANGE_POLL_SETTLE_SECONDS", 5.0, 0.0, 300.0),
    "initial_lookback_seconds": _Bound(
        "RAVEN_LMS_CHANGE_POLL_INITIAL_LOOKBACK_SECONDS", 3600.0, 0.0, 30 * 86_400.0
    ),
    "page_size": _Bound("RAVEN_LMS_CHANGE_POLL_PAGE_SIZE", 100, 1, 500, integer=True),
    "max_notices": _Bound("RAVEN_LMS_CHANGE_POLL_MAX_NOTICES", 50, 1, 1000, integer=True),
    "backoff_max_seconds": _Bound("RAVEN_LMS_CHANGE_POLL_BACKOFF_MAX_SECONDS", 600.0, 5.0, 3600.0),
}


@dataclass(frozen=True, slots=True)
class LmsChangePollSettings:
    """The LMS change poller that replaces the bridge's ``doc_events`` notice.

    Only in ``RAVEN_INTEGRATION_MODE=rest`` with ``RAVEN_LMS_SYNC_ENABLED=true``.
    Every ``interval_seconds`` it lists ``LMS Course``, ``Course Chapter``,
    ``Course Lesson`` and lesson ``File`` rows whose ``modified`` passed their
    cursor (``rag_raven_inbox_cursors``, one leased row per doctype) and asks
    for a targeted sync of each, merged into one debounced job; more than
    ``max_notices`` changes in one poll ask for one full sync instead.  The
    cursor never passes ``now - settle_seconds``.  A first run starts
    ``initial_lookback_seconds`` back.  Reorders and deletions move no
    ``modified``; the periodic full sync (``RAVEN_LMS_SYNC_INTERVAL_SECONDS``)
    covers them.
    """

    enabled: bool = False
    interval_seconds: float = 60.0
    lease_seconds: float = 180.0
    settle_seconds: float = 5.0
    initial_lookback_seconds: float = 3600.0
    page_size: int = 100
    max_notices: int = 50
    backoff_max_seconds: float = 600.0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise FrappeRestSettingsError("RAVEN_LMS_CHANGE_POLL_ENABLED must be true or false")
        for field_name, bound in _LMS_CHANGE_NUMBERS.items():
            _check_number(getattr(self, field_name), bound)
        if self.lease_seconds <= self.interval_seconds:
            raise FrappeRestSettingsError(
                "RAVEN_LMS_CHANGE_POLL_LEASE_SECONDS must exceed RAVEN_LMS_CHANGE_POLL_INTERVAL_SECONDS"
            )
        if self.backoff_max_seconds < self.interval_seconds:
            raise FrappeRestSettingsError(
                "RAVEN_LMS_CHANGE_POLL_BACKOFF_MAX_SECONDS must not be below RAVEN_LMS_CHANGE_POLL_INTERVAL_SECONDS"
            )

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LmsChangePollSettings":
        env = os.environ if environ is None else environ
        raw_enabled = (env.get("RAVEN_LMS_CHANGE_POLL_ENABLED") or "false").strip().lower()
        if raw_enabled not in {"true", "false"}:
            raise FrappeRestSettingsError("RAVEN_LMS_CHANGE_POLL_ENABLED must be true or false")
        numbers = {name: _parse_number(env.get(bound.env), bound) for name, bound in _LMS_CHANGE_NUMBERS.items()}
        return cls(enabled=raw_enabled == "true", **numbers)
