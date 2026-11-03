"""Failed bearer checks per client address (``raven``; mobile auth hardening, 2026-11-02).

``FailedAuthLimiter`` is the port the bearer check (``auth.py``) owns: it
records one failed check of a client address and says whether that address
is over its budget (``ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE``).

``InProcessFailedAuthLimiter`` is the first version: a fixed one-minute window
per address in a bounded, thread-safe dict of this process.  It is **per
process**: with N API replicas an address may fail up to N times the budget
before every replica refuses it.  A shared store (Redis ``INCR`` + ``EXPIRE``
on ``failed-auth:<ip>:<minute>``) replaces it by implementing the same two
methods and changing only the composition root.

Only the address is kept -- never a token, a user or a hash of either.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock
from typing import Protocol, runtime_checkable

__all__ = ["FailedAuthLimiter", "InProcessFailedAuthLimiter"]

_WINDOW_SECONDS = 60.0
_DEFAULT_MAX_ADDRESSES = 10_000


@runtime_checkable
class FailedAuthLimiter(Protocol):
    def throttled(self, client_ip: str) -> bool:
        """True when ``client_ip`` already used its failed-check budget in this window."""
        ...

    def record_failure(self, client_ip: str) -> None:
        """Count one failed bearer check of ``client_ip``."""
        ...


class InProcessFailedAuthLimiter:
    """Fixed one-minute windows per address; the oldest address is evicted past ``max_addresses``."""

    def __init__(
        self,
        *,
        per_minute: int,
        max_addresses: int = _DEFAULT_MAX_ADDRESSES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(per_minute, bool) or not isinstance(per_minute, int) or per_minute < 1:
            raise ValueError("per_minute must be a positive integer")
        self._limit = per_minute
        self._max = max(int(max_addresses), 1)
        self._clock = clock
        self._lock = Lock()
        self._windows: OrderedDict[str, tuple[int, int]] = OrderedDict()

    def _window(self) -> int:
        return int(self._clock() // _WINDOW_SECONDS)

    def throttled(self, client_ip: str) -> bool:
        with self._lock:
            entry = self._windows.get(client_ip)
            return entry is not None and entry[0] == self._window() and entry[1] >= self._limit

    def record_failure(self, client_ip: str) -> None:
        window = self._window()
        with self._lock:
            entry = self._windows.get(client_ip)
            count = entry[1] + 1 if entry is not None and entry[0] == window else 1
            self._windows[client_ip] = (window, count)
            self._windows.move_to_end(client_ip)
            while len(self._windows) > self._max:
                self._windows.popitem(last=False)
