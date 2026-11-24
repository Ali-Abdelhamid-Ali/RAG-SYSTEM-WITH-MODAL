"""Plan 2026-11-23, Part 3: the expired-generation sweep runs at most once per interval per process."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import scr.integrations.raven_job_service as jobs
from scr.integrations.raven_job_capacity import DispatcherCapacitySettings


def _dispatcher(interval: float, calls: list[str]):
    async def repo_call(method: str, **_kwargs):
        calls.append(method)

    capacity = DispatcherCapacitySettings(quarantine_interval_seconds=interval)
    return SimpleNamespace(_settings=SimpleNamespace(capacity=capacity), _repo_call=repo_call)


def _sweep(dispatcher, times: int, clock: list[float], monkeypatch) -> None:
    monkeypatch.setattr(jobs.time, "monotonic", lambda: clock[0])
    for _ in range(times):
        asyncio.run(jobs.RavenJobDispatcher._quarantine_expired_generations(dispatcher))


def test_zero_keeps_sweeping_before_every_claim(monkeypatch) -> None:
    calls: list[str] = []
    _sweep(_dispatcher(0.0, calls), 4, [10.0], monkeypatch)
    assert calls == ["quarantine_expired_generations"] * 4


def test_an_interval_skips_sweeps_until_it_has_passed(monkeypatch) -> None:
    calls: list[str] = []
    clock = [100.0]
    dispatcher = _dispatcher(5.0, calls)
    _sweep(dispatcher, 3, clock, monkeypatch)
    assert len(calls) == 1
    clock[0] += 4.9
    _sweep(dispatcher, 1, clock, monkeypatch)
    assert len(calls) == 1
    clock[0] += 0.2
    _sweep(dispatcher, 1, clock, monkeypatch)
    assert len(calls) == 2


def test_the_interval_is_bounded() -> None:
    assert DispatcherCapacitySettings.from_environment({}).quarantine_interval_seconds == 0.0
    assert DispatcherCapacitySettings.from_environment(
        {"RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS": "5"}).quarantine_interval_seconds == 5.0
    with pytest.raises(ValueError):
        DispatcherCapacitySettings.from_environment({"RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS": "61"})
