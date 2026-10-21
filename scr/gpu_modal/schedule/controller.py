"""One idempotent reconciliation; callers schedule ticks, no hidden poll loop."""
from __future__ import annotations

import fcntl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from .contract import ServiceHours, WakeMeasurement
from .state import AdmissionState, read_state, write_state


class Capacity(Protocol):
    def minimum(self) -> int: ...
    def scale(self, minimum: int) -> None: ...
    def ready(self) -> bool: ...
    def drained(self, closed_since: float, now: float) -> bool: ...


def reconcile(hours: ServiceHours, digest: str, path: Path, capacity: Capacity | None, *,
              now: datetime | None = None, dry_run: bool = True,
              wake: WakeMeasurement | None = None) -> dict[str, object]:
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError('an aware instant is required')
    instant = instant.astimezone(UTC)
    desired = hours.desired(instant)
    if wake is not None and wake.ready_at > instant.timestamp():
        raise ValueError('future wake evidence is refused')
    if dry_run:
        return {'desired': desired, 'dry_run': True, 'schedule_enabled': hours.enabled}
    if capacity is None:
        raise ValueError('apply requires a capacity adapter')
    # One shared lock across processes, including a restart or competing timer.
    # Keep this directory local to one controller host; not an NFS lock.
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _apply(hours, digest, path, capacity, instant, desired, wake)


def _apply(hours: ServiceHours, digest: str, path: Path, capacity: Capacity,
           now: datetime, desired: str, wake: WakeMeasurement | None) -> dict[str, object]:
    stamp = now.timestamp()
    previous = read_state(path)
    same_policy = previous is not None and previous.schedule_sha256 == digest
    closed_since = previous.closed_since if same_policy and previous.phase != 'open' else None
    if closed_since is None or closed_since > stamp:
        closed_since = stamp
    measurement = previous.last_wake if same_policy else None
    if wake is not None and (measurement is None or wake.requested_at > measurement.requested_at):
        measurement = wake

    def publish(phase: str) -> None:
        until = min(stamp + hours.lease_seconds,
                    (now.replace(second=0, microsecond=0) + timedelta(minutes=1)).timestamp())
        write_state(path, AdmissionState(schedule_sha256=digest, phase=phase,
                    observed_at=stamp, valid_until=until, closed_since=None if phase == 'open' else closed_since,
                    last_wake=measurement))

    current = capacity.minimum()
    if desired == 'baseline':
        # min0 is an autoscaling floor, not a stop. Preserve a durable admission
        # barrier until all workers acknowledge drain before lowering a warm floor.
        if current != 0:
            publish('draining')
            drained = (stamp >= closed_since + hours.drain_grace_seconds and
                       capacity.drained(closed_since, stamp))
            if not drained:
                return {'desired': desired, 'phase': 'draining', 'dry_run': False,
                        'schedule_enabled': hours.enabled,
                        'cold_start': measurement.evidence() if measurement else None}
            capacity.scale(0)
        # No health request: it would wake an idle Server every controller tick.
        # Cold readiness is the request-triggered dispatch controller's gate.
        phase = 'open'
    else:
        publish('prewarm')
        if current != 1:
            capacity.scale(1)
        phase = 'open' if capacity.ready() else 'prewarm'
    publish(phase)
    return {'desired': desired, 'phase': phase, 'dry_run': False, 'schedule_enabled': hours.enabled,
            'cold_start': measurement.evidence() if measurement else None}
