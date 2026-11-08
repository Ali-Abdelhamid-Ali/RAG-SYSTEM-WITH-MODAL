"""``tools.dev.model_ready.wait_until_ready`` (release 2026-11-08, C1)."""

from __future__ import annotations

import asyncio

import pytest

from tools.dev.model_ready import ModelNotReady, wait_until_ready


class Probe:
    def __init__(self, *states: str) -> None:
        self.states, self.calls, self.verified = list(states), 0, []

    async def state(self, *, require_verified: bool = False) -> str:
        self.calls += 1
        self.verified.append(require_verified)
        return self.states.pop(0) if self.states else "starting"


def run(coro):
    return asyncio.run(coro)


def clocked():
    now = [0.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    return (lambda: now[0]), sleep


def test_returns_on_the_first_verified_ready_without_sleeping() -> None:
    clock, sleep = clocked()
    probe = Probe("ready")
    assert run(wait_until_ready(readiness=probe, clock=clock, sleep=sleep)) == "ready"
    assert probe.calls == 1 and probe.verified == [True]


def test_polls_through_starting_and_unavailable_until_ready() -> None:
    clock, sleep = clocked()
    logged: list[str] = []
    probe = Probe("starting", "unavailable", "ready")
    assert run(wait_until_ready(readiness=probe, clock=clock, sleep=sleep, poll_seconds=10, log=logged.append)) == "ready"
    assert probe.calls == 3 and len(logged) == 2


def test_times_out_with_the_last_state() -> None:
    clock, sleep = clocked()
    with pytest.raises(ModelNotReady) as raised:
        run(wait_until_ready(readiness=Probe(), clock=clock, sleep=sleep, timeout_seconds=30, poll_seconds=10))
    assert raised.value.last_state == "starting"


def test_needs_a_url_or_a_probe_and_positive_bounds() -> None:
    with pytest.raises(ValueError):
        run(wait_until_ready())
    with pytest.raises(ValueError):
        run(wait_until_ready(readiness=Probe("ready"), timeout_seconds=0))
