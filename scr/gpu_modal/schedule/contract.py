"""Versioned wall-clock policy. All runtime decisions use aware UTC instants."""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from pathlib import Path
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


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


class WakeMeasurement(Contract):
    """Trusted lifecycle collector metadata; never inferred from deployment age."""
    contract: Literal['generation-wake-v1'] = 'generation-wake-v1'
    wake_id: str = Field(pattern='^[a-zA-Z0-9_-]{1,64}$')
    requested_at: float = Field(ge=0, allow_inf_nan=False)
    allocated_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ready_at: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode='after')
    def ordered(self) -> Self:
        if self.ready_at < self.requested_at or (self.allocated_at is not None and
                not self.requested_at <= self.allocated_at <= self.ready_at):
            raise ValueError('wake timestamps must be ordered')
        return self

    def evidence(self) -> dict[str, object]:
        return {**self.model_dump(), 'time_to_ready_seconds': self.ready_at - self.requested_at,
                'capacity_wait_seconds': None if self.allocated_at is None else
                    self.allocated_at - self.requested_at}


class ServiceHours(Contract):
    contract: Literal['generation-floor-v2'] = 'generation-floor-v2'
    enabled: bool = Field(default=False, strict=True)
    timezone: str = 'UTC'
    weekly: tuple[WeeklyWindow, ...] = ()
    exceptions: dict[date, tuple[Window, ...]] = Field(default_factory=dict)
    holidays: frozenset[date] = frozenset()
    scaledown_window: Literal[600] = 600
    canary_wake: WakeMeasurement | None = None
    lease_seconds: int = Field(default=30, strict=True, ge=1, le=60)
    drain_grace_seconds: int = Field(default=2, strict=True, ge=2, le=3600)
    target_concurrency: Literal[1, 2, 4] = 1
    max_concurrency: Literal[1, 2, 4] = 1
    operations_owner: str = ''
    budget_owner: str = ''
    approval_version: str = ''

    @field_validator('target_concurrency', 'max_concurrency', mode='before')
    @classmethod
    def integer_concurrency(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError('schedule concurrency must be an integer')
        return value

    @model_validator(mode='after')
    def approved(self) -> Self:
        if self.target_concurrency > self.max_concurrency:
            raise ValueError('schedule requires target concurrency <= maximum')
        if (self.target_concurrency, self.max_concurrency) != (1, 1) and not self.approval_version.strip():
            raise ValueError('changed schedule concurrency requires explicit approval')
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('timezone must be an installed IANA name') from None
        if self.enabled and not all(s.strip() for s in (self.operations_owner, self.budget_owner, self.approval_version)):
            raise ValueError('peak warm requires operations/budget owners and approval')
        if self.enabled and (self.canary_wake is None or
                self.canary_wake.ready_at - self.canary_wake.requested_at <= 60):
            raise ValueError('peak warm requires measured canary time-to-ready above 60 seconds')
        if self.enabled and not (self.weekly or self.exceptions):
            raise ValueError('peak warm requires explicit windows')
        return self

    def is_open(self, now: datetime) -> bool:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError('an aware instant is required')
        if not self.enabled:
            return False
        local = now.astimezone(ZoneInfo(self.timezone))
        day = local.date()
        if day in self.holidays:
            return False
        windows = self.exceptions.get(day, tuple(w for w in self.weekly if w.weekday == local.weekday()))
        clock = local.hour * 60 + local.minute
        return any(minute(w.start) <= clock < minute(w.end) for w in windows)

    def desired(self, now: datetime) -> Literal['warm', 'baseline']:
        # Peak windows govern the warm floor only; generation admission is all day.
        return 'warm' if self.is_open(now) else 'baseline'


def load_hours(path: Path, expected_sha256: str) -> ServiceHours:
    raw = path.read_bytes()
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('service-hours contract digest mismatch or size limit')
    return ServiceHours.model_validate_json(raw)
