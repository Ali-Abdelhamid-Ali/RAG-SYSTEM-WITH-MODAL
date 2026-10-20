"""One idempotent reconciliation; callers schedule ticks, no hidden poll loop."""
from __future__ import annotations

import fcntl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from .contract import ServiceHours
from .state import AdmissionState, read_state, write_state


class Capacity(Protocol):
    def minimum(self) -> int: ...
    def scale(self, minimum: int) -> None: ...
    def ready(self) -> bool: ...
    def drained(self, closed_since: float, now: float) -> bool: ...


def reconcile(hours: ServiceHours, digest: str, path: Path, capacity: Capacity | None, *,
              now: datetime | None = None, dry_run: bool = True) -> dict[str, object]:
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError('an aware instant is required')
    instant = instant.astimezone(UTC)
    desired = hours.desired(instant)
    if dry_run:
        return {'desired': desired, 'dry_run': True, 'schedule_enabled': hours.enabled}
    if capacity is None:
        raise ValueError('apply requires a capacity adapter')
    # One shared lock across processes, including a restart or competing timer.
    # Keep this directory local to one controller host; not an NFS lock.
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _apply(hours, digest, path, capacity, instant, desired)


def _apply(hours: ServiceHours, digest: str, path: Path, capacity: Capacity,
           now: datetime, desired: str) -> dict[str, object]:
    stamp = now.timestamp()
    previous = read_state(path)
    # Disabled reconciliation restores min1 even after an enabled deployment;
    # it never opens a non-serving-test deployment (enforced by the adapter).
    same_policy = previous is not None and previous.schedule_sha256 == digest
    closed_since = previous.closed_since if same_policy and previous.phase != 'open' else None
    if closed_since is None or closed_since > stamp:
        closed_since = stamp

    def publish(phase: str) -> None:
        # A short lease also expires at the next wall minute. Thus even a
        # controller crash immediately before a closing boundary cannot serve
        # past it. No rolling next-open timestamp serves as an admission grant.
        until = min(stamp + hours.lease_seconds,
                    (now.replace(second=0, microsecond=0) + timedelta(minutes=1)).timestamp())
        write_state(path, AdmissionState(schedule_sha256=digest, phase=phase,
                    observed_at=stamp, valid_until=until, closed_since=None if phase == 'open' else closed_since))

    if desired == 'closed':
        publish('draining')  # durable admission barrier precedes every SDK call
        # On first observation/restart with unknown state restore min1 until
        # the drain is proven; do not infer safety from an old SDK override.
        # The persisted closed receipt remains valid while admission stays
        # closed under the same policy. Expiring collector samples must not
        # accidentally restore min1 and warm the pool in the middle of a night.
        drained = bool(same_policy and previous.phase == 'closed') or (
            stamp >= closed_since + hours.drain_grace_seconds and capacity.drained(closed_since, stamp))
        target = 0 if drained else 1
        if capacity.minimum() != target:
            capacity.scale(target)
        phase = 'closed' if drained else 'draining'
        publish(phase)
    else:
        # Leave a still-valid open lease in place while checking readiness.
        # All other cases remain durably closed if SDK/probe fails or crashes.
        if not (same_policy and previous.admits(stamp) and desired == 'open'):
            publish('prewarm')
        if capacity.minimum() != 1:
            capacity.scale(1)
        ready = capacity.ready()
        phase = 'open' if desired == 'open' and ready else 'prewarm'
        publish(phase)
    return {'desired': desired, 'phase': phase, 'dry_run': False, 'schedule_enabled': hours.enabled}
