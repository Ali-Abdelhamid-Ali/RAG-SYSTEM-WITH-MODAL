"""Versioned wall-clock policy. All runtime decisions use aware UTC instants."""
from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)


def minute(value: str) -> int:
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00', value):
        raise ValueError('windows require HH:MM')
    hours, minutes = map(int, value.split(':'))
    return hours * 60 + minutes


class Window(Contract):
    start: str
    end: str

    @model_validator(mode='after')
    def ordered(self) -> Self:
        if minute(self.start) >= minute(self.end):
            raise ValueError('split overnight windows at midnight; start must precede end')
        return self


class WeeklyWindow(Window):
    weekday: int = Field(strict=True, ge=0, le=6)  # Monday = 0


class ServiceHours(Contract):
    contract: Literal['service-hours-v1'] = 'service-hours-v1'
    enabled: bool = Field(default=False, strict=True)
    timezone: str = 'UTC'
    weekly: tuple[WeeklyWindow, ...] = ()
    exceptions: dict[date, tuple[Window, ...]] = Field(default_factory=dict)
    holidays: frozenset[date] = frozenset()
    warm_lead_seconds: int = Field(default=600, strict=True, ge=0, le=86400)
    lease_seconds: int = Field(default=30, strict=True, ge=1, le=60)
    drain_grace_seconds: int = Field(default=2, strict=True, ge=2, le=3600)
    operations_owner: str = ''
    budget_owner: str = ''
    approval_version: str = ''

    @model_validator(mode='after')
    def approved(self) -> Self:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('timezone must be an installed IANA name') from None
        if self.enabled and not all(s.strip() for s in (self.operations_owner, self.budget_owner, self.approval_version)):
            raise ValueError('enabled service hours require operations/budget owners and approval')
        return self

    def is_open(self, now: datetime) -> bool:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('an aware instant is required')
        if not self.enabled:
            return True
        local = now.astimezone(ZoneInfo(self.timezone))
        day = local.date()
        if day in self.holidays:
            return False
        windows = self.exceptions.get(day, tuple(w for w in self.weekly if w.weekday == local.weekday()))
        clock = local.hour * 60 + local.minute
        return any(minute(w.start) <= clock < minute(w.end) for w in windows)

    def desired(self, now: datetime) -> Literal['open', 'prewarm', 'closed']:
        if self.is_open(now):
            return 'open'
        now = now.astimezone(UTC)
        # Minute precision belongs to the contract. Iterating real UTC minutes
        # handles skipped/repeated local times without constructing imaginary
        # wall times. Work is bounded by the <=24h warm lead, not a calendar year.
        boundary = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        until = now + timedelta(seconds=self.warm_lead_seconds)
        while boundary <= until:
            if self.is_open(boundary):
                return 'prewarm'
            boundary += timedelta(minutes=1)
        return 'closed'


def load_hours(path: Path, expected_sha256: str) -> ServiceHours:
    raw = path.read_bytes()
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('service-hours contract digest mismatch or size limit')
    return ServiceHours.model_validate_json(raw)
