"""``ModelWaitGate``: the library worker waits for a cold GPU instead of failing (2026-11-04)."""

from __future__ import annotations

import pytest

from scr.stores.library.model_wait import LibraryModelWaitSettings, ModelWaitGate


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Probe:
    def __init__(self, *states: str) -> None:
        self.states = list(states)
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.states.pop(0) if self.states else "starting"


SETTINGS = LibraryModelWaitSettings(max_wait_seconds=300, poll_seconds=10)


def test_an_open_gate_claims_without_probing() -> None:
    probe = Probe()
    gate = ModelWaitGate(probe=probe, settings=SETTINGS, clock=Clock())
    assert gate.may_claim() and probe.calls == 0


def test_a_cold_start_refunds_closes_and_waits_until_ready() -> None:
    clock, probe = Clock(), Probe("starting", "ready")
    gate = ModelWaitGate(probe=probe, settings=SETTINGS, clock=clock)
    assert gate.cold_start_seen() is True and gate.waiting
    assert gate.may_claim() is False          # probe 1: starting
    clock.now = 5
    assert gate.may_claim() is False and probe.calls == 1, "no probe before poll_seconds"
    clock.now = 10
    assert gate.may_claim() is True and not gate.waiting  # probe 2: ready


def test_a_model_that_never_comes_up_opens_the_gate_and_stops_the_refunds() -> None:
    clock = Clock()
    gate = ModelWaitGate(probe=Probe(), settings=SETTINGS, clock=clock)
    assert gate.cold_start_seen()
    clock.now = 300
    assert gate.may_claim() is True and not gate.waiting
    assert gate.cold_start_seen() is False, "a broken GPU spends the normal attempts"
    gate.model_proven_ready()
    assert gate.cold_start_seen() is True


def test_without_a_probe_or_when_disabled_nothing_changes() -> None:
    assert ModelWaitGate(probe=None).cold_start_seen() is False
    disabled = ModelWaitGate(probe=Probe(), settings=LibraryModelWaitSettings(enabled=False))
    assert disabled.cold_start_seen() is False and disabled.may_claim()


def test_the_settings_are_read_and_bounded() -> None:
    assert LibraryModelWaitSettings.from_environment({}) == LibraryModelWaitSettings()
    read = LibraryModelWaitSettings.from_environment({
        "RAVEN_LIBRARY_MODEL_WAIT_ENABLED": "false", "RAVEN_LIBRARY_MODEL_WAIT_MAX_SECONDS": "600",
        "RAVEN_LIBRARY_MODEL_WAIT_POLL_SECONDS": "5",
    })
    assert read == LibraryModelWaitSettings(enabled=False, max_wait_seconds=600, poll_seconds=5)
    for env in ({"RAVEN_LIBRARY_MODEL_WAIT_ENABLED": "yes"}, {"RAVEN_LIBRARY_MODEL_WAIT_MAX_SECONDS": "10"},
                {"RAVEN_LIBRARY_MODEL_WAIT_POLL_SECONDS": "0"}, {"RAVEN_LIBRARY_MODEL_WAIT_POLL_SECONDS": "x"}):
        with pytest.raises(ValueError):
            LibraryModelWaitSettings.from_environment(env)
