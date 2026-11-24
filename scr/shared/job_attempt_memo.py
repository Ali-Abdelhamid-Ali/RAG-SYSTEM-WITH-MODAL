"""Reads one job attempt may share (plan 2026-11-23, Part 3 (أ)3 / (ب)2).

One answer attempt read some facts twice within seconds: the student's fresh
library identity (preflight, then preparation), whether the chosen material
has search candidates (the same two places), and a mobile conversation's rows
(source verification, then history).  ``job_attempt_scope()`` opens a
container for one attempt; a reader ``remember``s what it read under its own
namespace and ``recall``s it on the next call of the same attempt, only while
it is younger than ``RAVEN_JOB_ATTEMPT_MEMO_SECONDS`` (0, the default, never
reuses).

* Only a successful read is kept: a refusal or an outage raises and the next
  call reads again.
* Nothing outlives the attempt: a requeued job (cold model, busy channel)
  gets a new scope on its next claim, so a long wait always reads again.
* Outside a scope (the API, the library worker, tests) nothing is kept.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Hashable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

__all__ = [
    "JOB_ATTEMPT_MEMO_SECONDS_ENV",
    "JobAttemptMemoSettings",
    "job_attempt_scope",
    "recall",
    "remember",
]

JOB_ATTEMPT_MEMO_SECONDS_ENV = "RAVEN_JOB_ATTEMPT_MEMO_SECONDS"
_MAX_SECONDS = 300.0
_MISSING = object()


@dataclass(frozen=True, slots=True)
class JobAttemptMemoSettings:
    """How long one attempt may reuse a read (0: never)."""

    max_age_seconds: float = 0.0

    def __post_init__(self) -> None:
        value = self.max_age_seconds
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= _MAX_SECONDS:
            raise ValueError(f"{JOB_ATTEMPT_MEMO_SECONDS_ENV} must be 0..{_MAX_SECONDS:g}")

    @property
    def enabled(self) -> bool:
        return self.max_age_seconds > 0

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] | None = None) -> "JobAttemptMemoSettings":
        raw = (environment if environment is not None else os.environ).get(JOB_ATTEMPT_MEMO_SECONDS_ENV, "").strip()
        if not raw:
            return cls()
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{JOB_ATTEMPT_MEMO_SECONDS_ENV} must be a number") from None
        return cls(max_age_seconds=value)


class _Memo:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._values: dict[tuple[str, Hashable], tuple[float, Any]] = {}

    def recall(self, key: tuple[str, Hashable], *, max_age_seconds: float) -> Any:
        with self._lock:
            entry = self._values.get(key)
        if entry is None or self._clock() - entry[0] > max_age_seconds:
            return _MISSING
        return entry[1]

    def remember(self, key: tuple[str, Hashable], value: Any) -> None:
        with self._lock:
            self._values[key] = (self._clock(), value)


_SCOPE: ContextVar[_Memo | None] = ContextVar("rag_job_attempt_memo", default=None)


@contextmanager
def job_attempt_scope(*, clock: Callable[[], float] = time.monotonic) -> Iterator[None]:
    """One job attempt's memo; visible in worker threads (``anyio.to_thread`` copies the context)."""

    token = _SCOPE.set(_Memo(clock))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def recall(namespace: str, key: Hashable, settings: JobAttemptMemoSettings) -> tuple[bool, Any]:
    """``(True, value)`` for this attempt's earlier read, else ``(False, None)`` (read again)."""

    memo = _SCOPE.get()
    if memo is None or not settings.enabled:
        return False, None
    value = memo.recall((namespace, key), max_age_seconds=settings.max_age_seconds)
    return (False, None) if value is _MISSING else (True, value)


def remember(namespace: str, key: Hashable, value: Any, settings: JobAttemptMemoSettings) -> None:
    memo = _SCOPE.get()
    if memo is not None and settings.enabled:
        memo.remember((namespace, key), value)
