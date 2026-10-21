"""Atomic, leased admission state shared read-only with every gateway worker."""
from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, ValidationError, model_validator

from scr.gpu_modal.manifest import load_manifest

from .contract import Contract, WakeMeasurement


class AdmissionState(Contract):
    contract: Literal['service-hours-state-v1'] = 'service-hours-state-v1'
    schedule_sha256: str = Field(pattern='^[0-9a-f]{64}$')
    phase: Literal['open', 'prewarm', 'closed', 'draining']
    observed_at: float = Field(allow_inf_nan=False, ge=0)
    valid_until: float = Field(allow_inf_nan=False, ge=0)
    last_wake: WakeMeasurement | None = None
    closed_since: float | None = Field(default=None, allow_inf_nan=False, ge=0)

    @model_validator(mode='after')
    def consistent_barrier(self) -> Self:
        if self.phase == 'open':
            if self.closed_since is not None:
                raise ValueError('open state cannot assert a closed barrier')
        elif self.closed_since is None or self.closed_since > self.observed_at:
            raise ValueError('closed state requires a past admission barrier')
        return self

    def admits(self, now: float) -> bool:
        return self.phase == 'open' and self.observed_at <= now < self.valid_until <= self.observed_at + 60


class ClosedHoursRefusal(Contract):
    """Same shape as Refusal, pending shared ErrorCode.CLOSED_HOURS addition."""
    contract: Literal['assistant-v2'] = 'assistant-v2'
    code: Literal['closed_hours'] = 'closed_hours'
    request_id: str
    retryable: Literal[False] = False
    retry_after_ms: None = None


def read_state(path: Path) -> AdmissionState | None:
    try:
        if path.stat().st_size > 4096:
            return None
        return AdmissionState.model_validate_json(path.read_bytes())
    except (OSError, ValidationError, ValueError):
        return None


def write_state(path: Path, state: AdmissionState) -> None:
    """Replace within a mounted directory (never bind-mount the file inode)."""
    fd, temporary = tempfile.mkstemp(prefix='.hours-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(state.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def closed_hours(*, environment: Mapping[str, str] | None = None, now: float | None = None) -> bool:
    env = os.environ if environment is None else environment
    override = env.get('GATEWAY_CLOSED_HOURS', 'false').strip().lower()
    if override != 'false':  # true or malformed: fail closed
        return True
    try:
        policy = load_manifest()
    except ValueError:
        return True
    path = env.get('GATEWAY_SCHEDULE_STATE_FILE')
    if path is None:
        return policy.schedule_enabled or policy.profile != 'production'
    state = read_state(Path(path)) if path else None
    digest = env.get('GATEWAY_SCHEDULE_SHA256', '')
    return (policy.profile != 'production' or state is None or state.schedule_sha256 != digest
            or (policy.schedule_enabled and digest != policy.schedule_contract_sha256)
            or not state.admits(time.time() if now is None else now))


def drain_evidence(path: Path, closed_since: float, now: float, grace: int) -> bool:
    """A trusted collector must acknowledge *all* gateway workers after grace.

    A zero from one process's Prometheus registry is insufficient. Missing,
    stale or mismatched barrier evidence retains warm capacity indefinitely.
    """
    try:
        if path.stat().st_size > 4096:
            return False
        evidence = json.loads(path.read_bytes())
        return (set(evidence) == {'contract', 'closed_since', 'observed_at', 'all_gateways', 'inflight'}
                and evidence['contract'] == 'service-hours-drain-v1'
                and evidence['closed_since'] == closed_since
                and evidence['all_gateways'] is True
                and type(evidence['inflight']) is int and evidence['inflight'] == 0
                and closed_since + grace <= evidence['observed_at'] <= now
                and now - evidence['observed_at'] <= 30)
    except (OSError, ValueError, TypeError):
        return False
