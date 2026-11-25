"""Backlog-driven scale-out of the query server (plan 2026-11-10, phase 3.2).

Why: a 3500-question burst may arrive while the app is at zero.  Modal's own
autoscaler adds a container only after the first one is serving and its
inputs pass ``target_inputs``, so the second and third containers would start
three minutes late, and the owner's 8-minute budget (wake-up included) would
not hold.  The dispatcher knows the backlog; it asks for ``N`` containers at
once, and Modal starts all of them in parallel through
``modal.Server.update_autoscaler(min_containers=N)``, a runtime override that a
redeploy resets (Modal Server reference).

Safety:
* ``N`` is clamped to ``[0, ceiling]`` here, whatever the caller sends;
* every raise carries an expiry, and an expiry guard puts the floor back to 0
  once it passes, so a lost "release" call never leaves GPUs billing.  The
  guard exists only while a raise stands (2026-11-11, owner: nothing runs when
  there is no load): the scale function starts it with the first raise, it
  sleeps until the expiry, follows renewals, and ends once the floor is 0.  It
  replaces a cron that woke every minute all day;
* the static deploy stays ``min_containers=0`` (prepare2's scale-to-zero proof).

This module is stdlib-only so the small CPU function can load it without the
GPU image.  The Modal objects are passed in (``server``, ``store``).
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

__all__ = [
    "GUARD_BUDGET_SECONDS", "ScaleDecision", "ScaleRequestError", "apply_scale", "claim_guard", "expire_scale",
    "parse_scale_request", "run_expiry_guard", "reconcile_scale",
]

#: The longest a raise may stand before the cron puts it back.
MAX_TTL_SECONDS = 1_800
MIN_TTL_SECONDS = 30
_STORE_KEY = "query_server_floor"
_GUARD_KEY = "expiry_guard_until"
#: How long one guard runs before it hands over to a fresh one (a Modal
#: function has a timeout); a raise is at most MAX_TTL_SECONDS, renewals extend it.
GUARD_BUDGET_SECONDS = 3_600
#: The guard wakes this long after the recorded expiry, so it never races a renewal.
GUARD_GRACE_SECONDS = 5


class ScaleRequestError(ValueError):
    """The request body is not a valid scale request."""


class AutoscalerServer(Protocol):
    def update_autoscaler(self, *, min_containers: int | None = None, **kwargs: Any) -> Any: ...


class FloorStore(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...
    def __setitem__(self, key: str, value: Any) -> None: ...


@dataclass(frozen=True, slots=True)
class ScaleDecision:
    min_containers: int
    expires_at: float

    def as_dict(self) -> dict[str, float | int]:
        return {"min_containers": self.min_containers, "expires_at": round(self.expires_at, 3)}


def parse_scale_request(body: Any, *, ceiling: int) -> tuple[int, int]:
    """``(min_containers, ttl_seconds)`` from ``{"min_containers": n, "ttl_seconds": t}``."""

    if not isinstance(body, Mapping):
        raise ScaleRequestError("body must be an object")
    wanted = body.get("min_containers")
    ttl = body.get("ttl_seconds", 600)
    if isinstance(wanted, bool) or not isinstance(wanted, int) or wanted < 0:
        raise ScaleRequestError("min_containers must be a non-negative integer")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not MIN_TTL_SECONDS <= ttl <= MAX_TTL_SECONDS:
        raise ScaleRequestError(f"ttl_seconds must be {MIN_TTL_SECONDS}..{MAX_TTL_SECONDS}")
    if not 1 <= ceiling <= 10:
        raise ScaleRequestError("ceiling is misconfigured")
    return min(wanted, ceiling), ttl


def apply_scale(
    min_containers: int, ttl_seconds: int, *, server: AutoscalerServer, store: FloorStore,
    clock: Callable[[], float] = time.time,
) -> ScaleDecision:
    """Set the runtime floor and record when it expires (0 needs no expiry)."""

    decision = ScaleDecision(min_containers=min_containers, expires_at=clock() + ttl_seconds if min_containers else 0.0)
    record = {**decision.as_dict(), "version": uuid.uuid4().hex}
    store[_STORE_KEY] = record
    server.update_autoscaler(min_containers=min_containers)
    return decision


def expire_scale(*, server: AutoscalerServer, store: FloorStore, clock: Callable[[], float] = time.time,
                 expected_version: str | None = None) -> bool:
    """Expire only the observed lease; a renewal is never overwritten."""
    current = store.get(_STORE_KEY) or {}
    floor = current.get("min_containers", 0) if isinstance(current, Mapping) else 0
    expires = current.get("expires_at", 0.0) if isinstance(current, Mapping) else 0.0
    version = current.get("version") if isinstance(current, Mapping) else None
    if expected_version is not None and version != expected_version:
        return False
    if not floor or (isinstance(expires, (int, float)) and expires > clock()):
        return False
    server.update_autoscaler(min_containers=0)
    latest = store.get(_STORE_KEY) or {}
    if latest.get("version") != version:
        # The actual production caller serializes these operations. Reconcile
        # defensively if a different caller nevertheless raced a renewal.
        server.update_autoscaler(min_containers=latest.get("min_containers", 0))
        return False
    store[_STORE_KEY] = {"min_containers": 0, "expires_at": 0.0, "version": uuid.uuid4().hex}
    return True


def reconcile_scale(*, server: AutoscalerServer, store: FloorStore, clock: Callable[[], float] = time.time) -> None:
    """Retry the durable desired floor, or expire its observed version."""
    current = store.get(_STORE_KEY)
    if not isinstance(current, Mapping):
        return
    floor = current.get("min_containers", 0)
    expires = current.get("expires_at", 0.0)
    if floor and isinstance(expires, (int, float)) and expires <= clock():
        expire_scale(server=server, store=store, clock=clock, expected_version=current.get("version"))
    else:
        server.update_autoscaler(min_containers=floor)


def _floor(store: FloorStore) -> tuple[int, float]:
    current = store.get(_STORE_KEY) or {}
    if not isinstance(current, Mapping):
        return 0, 0.0
    floor = current.get("min_containers", 0)
    expires = current.get("expires_at", 0.0)
    return (floor if isinstance(floor, int) else 0), (float(expires) if isinstance(expires, (int, float)) else 0.0)


def claim_guard(*, store: FloorStore, clock: Callable[[], float] = time.time) -> bool:
    """``True`` when no guard is alive, after marking a new one alive for its budget.

    The scale function calls this after a raise and starts a guard only on
    ``True``, so one guard watches the floor however many renewals arrive.
    """

    alive_until = store.get(_GUARD_KEY) or 0.0
    now = clock()
    if isinstance(alive_until, (int, float)) and alive_until > now:
        return False
    store[_GUARD_KEY] = now + GUARD_BUDGET_SECONDS
    return True


def run_expiry_guard(
    *, server: AutoscalerServer, store: FloorStore, sleep: Callable[[float], None],
    clock: Callable[[], float] = time.time, budget_seconds: float = GUARD_BUDGET_SECONDS,
) -> str:
    """Wait for the standing raise to expire, then reset it; return why the guard ended.

    ``reset``: the raise expired and the floor is 0 again.  ``released``: the
    dispatcher already set 0.  ``budget``: the raise is still renewed when this
    guard's time is up, so the caller starts a fresh guard.  On ``reset`` and
    ``released`` the alive mark is cleared and the floor read once more, so a
    raise that landed meanwhile is never left without a guard.
    """

    deadline = clock() + budget_seconds
    while True:
        floor, expires = _floor(store)
        now = clock()
        if floor and expires <= now:
            reset = expire_scale(server=server, store=store, clock=clock)
            floor, _ = _floor(store)
            outcome = "reset" if reset else "released"
        elif not floor:
            outcome = "released"
        if not floor:
            store[_GUARD_KEY] = 0.0
            if _floor(store)[0]:          # a raise landed while ending
                store[_GUARD_KEY] = clock() + budget_seconds
                continue
            return outcome
        if now >= deadline:
            return "budget"
        sleep(max(0.0, min(expires - now + GUARD_GRACE_SECONDS, deadline - now)))
