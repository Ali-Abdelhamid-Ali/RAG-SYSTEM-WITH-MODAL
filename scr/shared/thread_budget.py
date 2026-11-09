"""The API process's worker-thread budget (capacity plan 2026-11-09, phase 3.3).

Every blocking call of a request (the token check, the enrolment read, the
acceptance transaction, the answer poll) runs in one of anyio's worker
threads.  anyio's default is 40 per event loop, fixed in code; under a burst
of 300 questions it is the API's real concurrency, so it is a setting:

``RAG_API_THREADS`` (default 40, anyio's own; 1..1024).  Production sizes it
to the API's database pool (``DB_POOL_SIZE`` + ``DB_MAX_OVERFLOW``), so a
request waits for a thread, never for a pooled connection (whose wait times
out after ``DB_POOL_TIMEOUT``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os

import anyio

__all__ = ["API_THREADS_ENV", "ApiThreadSettings"]

API_THREADS_ENV = "RAG_API_THREADS"
_DEFAULT_THREADS = 40
_MIN_THREADS = 1
_MAX_THREADS = 1024


@dataclass(frozen=True)
class ApiThreadSettings:
    threads: int = _DEFAULT_THREADS

    def __post_init__(self) -> None:
        if isinstance(self.threads, bool) or not isinstance(self.threads, int) or not (
            _MIN_THREADS <= self.threads <= _MAX_THREADS
        ):
            raise RuntimeError(f"{API_THREADS_ENV} must be an integer between {_MIN_THREADS} and {_MAX_THREADS}")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ApiThreadSettings":
        env = os.environ if environ is None else environ
        raw = (env.get(API_THREADS_ENV) or "").strip()
        if not raw:
            return cls()
        try:
            return cls(int(raw))
        except ValueError:
            raise RuntimeError(
                f"{API_THREADS_ENV} must be an integer between {_MIN_THREADS} and {_MAX_THREADS}"
            ) from None

    def install(self) -> None:
        """Resize the running event loop's default thread limiter (call inside the loop)."""

        anyio.to_thread.current_default_thread_limiter().total_tokens = self.threads
