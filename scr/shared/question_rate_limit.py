"""One question rate limit for a student across every channel (R5, 2026-11-05).

The owner's decision (``design/review/CHANNEL-PARITY-20261105.ar.md``): a
student may ask at most ``limit_per_window`` new questions per
``window_seconds``, counted across Raven and the mobile app together.  The
count is the student's accepted answer jobs in ``rag_chat_jobs`` (both
channels write there); a course command or an assistant turn (the
``assistant_command*`` answer reasons) is not a question and is not counted.
Each channel refuses in its own way: the mobile API with HTTP 429 and
``Retry-After``, the Raven inbox with ``RATE_LIMIT_NOTICE`` as its fixed
reply.

=========================================  ========  =====================================
Variable                                   Default   Meaning
=========================================  ========  =====================================
``RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW``    10        new questions per student per window,
                                                     1..1000, both channels together
``RAVEN_STUDENT_RATE_WINDOW_SECONDS``      300       the window, 1..86400 seconds
=========================================  ========  =====================================

Before R5 only the mobile API limited questions, with
``ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW`` / ``ASSISTANT_MOBILE_RATE_WINDOW_SECONDS``.
They are still read, as fallbacks, when the new name is unset, so an
existing environment keeps its numbers -- now for both channels.

Pure: settings and text only; no I/O, no first-party import.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

__all__ = [
    "LEGACY_RATE_LIMIT_ENV",
    "LEGACY_RATE_WINDOW_ENV",
    "QuestionRateLimitSettings",
    "RATE_LIMIT_ENV",
    "RATE_WINDOW_ENV",
]

RATE_LIMIT_ENV = "RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW"
RATE_WINDOW_ENV = "RAVEN_STUDENT_RATE_WINDOW_SECONDS"
#: The mobile-only names R5 replaced; read only when the new name is unset.
LEGACY_RATE_LIMIT_ENV = "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW"
LEGACY_RATE_WINDOW_ENV = "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS"

DEFAULT_LIMIT_PER_WINDOW = 10
DEFAULT_WINDOW_SECONDS = 300
_LIMIT_RANGE = (1, 1_000)
_WINDOW_RANGE = (1, 86_400)

#: The Raven reply to a question over the limit (Egyptian Arabic, like the
#: other inbox notices); ``{limit}`` and ``{window}`` come from the settings.
_NOTICE_TEMPLATE = "وصلت لحد الأسئلة: {limit} أسئلة كل {window}. استنى شوية وابعت تاني."


@dataclass(frozen=True, slots=True)
class QuestionRateLimitSettings:
    limit_per_window: int = DEFAULT_LIMIT_PER_WINDOW
    window_seconds: int = DEFAULT_WINDOW_SECONDS

    def __post_init__(self) -> None:
        for name, value, (low, high) in (
            (RATE_LIMIT_ENV, self.limit_per_window, _LIMIT_RANGE),
            (RATE_WINDOW_ENV, self.window_seconds, _WINDOW_RANGE),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise RuntimeError(f"{name} must be a whole number between {low} and {high}")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "QuestionRateLimitSettings":
        """Read once at the edge; the new name wins, then the mobile one, then the default."""

        return cls(
            limit_per_window=_whole(environ, RATE_LIMIT_ENV, LEGACY_RATE_LIMIT_ENV, DEFAULT_LIMIT_PER_WINDOW, _LIMIT_RANGE),
            window_seconds=_whole(environ, RATE_WINDOW_ENV, LEGACY_RATE_WINDOW_ENV, DEFAULT_WINDOW_SECONDS, _WINDOW_RANGE),
        )

    def notice(self) -> str:
        """The fixed Raven reply to a refused question, with this limit and window."""

        return _NOTICE_TEMPLATE.format(limit=self.limit_per_window, window=_window_words(self.window_seconds))


def _whole(environ: Mapping[str, str], name: str, legacy: str, default: int, bounds: tuple[int, int]) -> int:
    """One whole number from ``name``, else ``legacy``, else ``default``; the error names the variable read."""

    raw = (environ.get(name) or "").strip()
    used = name
    if not raw:
        raw = (environ.get(legacy) or "").strip()
        used = legacy
    if not raw:
        return default
    low, high = bounds
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise RuntimeError(f"{used} must be a whole number between {low} and {high}")
    return int(raw)


def _window_words(seconds: int) -> str:
    """``300`` -> ``5 دقايق``; a window that is not whole minutes is said in seconds."""

    if seconds % 60:
        return f"{seconds} ثانية"
    minutes = seconds // 60
    return "دقيقة" if minutes == 1 else f"{minutes} دقايق"
