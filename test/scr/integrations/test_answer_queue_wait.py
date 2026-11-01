"""The durable answer queue's one deadline and backoff (owner's decision, 2026-11-01)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scr.integrations.answer_queue_wait import (
    DEFAULT_QUEUE_MAX_WAIT_SECONDS,
    DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS,
    DEFAULT_QUEUE_WAIT_POLL_SECONDS,
    MAX_QUEUE_MAX_WAIT_SECONDS,
    QUEUE_MAX_WAIT_ENV,
    QUEUE_WAIT_MAX_DELAY_ENV,
    QUEUE_WAIT_POLL_ENV,
    AnswerQueueWaitSettings,
    next_wait,
    queue_deadline,
)

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _clear(monkeypatch) -> None:
    for name in (QUEUE_MAX_WAIT_ENV, QUEUE_WAIT_POLL_ENV, QUEUE_WAIT_MAX_DELAY_ENV):
        monkeypatch.delenv(name, raising=False)


def test_the_queue_wait_settings_have_the_owners_defaults_bounds_and_an_off_switch(monkeypatch) -> None:
    _clear(monkeypatch)
    settings = AnswerQueueWaitSettings.from_environment()
    assert settings == AnswerQueueWaitSettings()
    assert (settings.max_wait_seconds, settings.poll_seconds, settings.max_delay_seconds) == (480.0, 5.0, 30.0)
    assert DEFAULT_QUEUE_MAX_WAIT_SECONDS == MAX_QUEUE_MAX_WAIT_SECONDS == 480.0
    assert (DEFAULT_QUEUE_WAIT_POLL_SECONDS, DEFAULT_QUEUE_WAIT_MAX_DELAY_SECONDS) == (5.0, 30.0)
    assert settings.enabled
    monkeypatch.setenv(QUEUE_MAX_WAIT_ENV, "0")
    assert AnswerQueueWaitSettings.from_environment().enabled is False
    for bad in ("481", "-1", "soon", "nan"):
        monkeypatch.setenv(QUEUE_MAX_WAIT_ENV, bad)
        with pytest.raises(ValueError, match=QUEUE_MAX_WAIT_ENV):
            AnswerQueueWaitSettings.from_environment()
    _clear(monkeypatch)
    monkeypatch.setenv(QUEUE_WAIT_POLL_ENV, "0.1")
    with pytest.raises(ValueError, match=QUEUE_WAIT_POLL_ENV):
        AnswerQueueWaitSettings.from_environment()
    _clear(monkeypatch)
    monkeypatch.setenv(QUEUE_WAIT_MAX_DELAY_ENV, "121")
    with pytest.raises(ValueError, match=QUEUE_WAIT_MAX_DELAY_ENV):
        AnswerQueueWaitSettings.from_environment()
    # The longest delay may not be shorter than the first one.
    with pytest.raises(ValueError, match=QUEUE_WAIT_MAX_DELAY_ENV):
        AnswerQueueWaitSettings(poll_seconds=10.0, max_delay_seconds=5.0)
    with pytest.raises(ValueError):
        AnswerQueueWaitSettings(max_wait_seconds=True)  # type: ignore[arg-type]


def test_the_deadline_is_acceptance_plus_the_max_wait_whatever_the_claims() -> None:
    settings = AnswerQueueWaitSettings()
    accepted = NOW - timedelta(minutes=3)
    deadline = queue_deadline(
        accepted_at=accepted, first_claimed_at=NOW - timedelta(seconds=1), now=NOW, settings=settings,
    )
    assert deadline == accepted + timedelta(seconds=480)
    # MariaDB DATETIME is zone-less UTC.
    naive = queue_deadline(accepted_at=accepted.replace(tzinfo=None), first_claimed_at=None, now=NOW, settings=settings)
    assert naive == deadline
    # A legacy row without acceptance falls back to its first claim, then to now.
    assert queue_deadline(accepted_at=None, first_claimed_at=accepted, now=NOW, settings=settings) == deadline
    assert queue_deadline(accepted_at=None, first_claimed_at=None, now=NOW, settings=settings) == NOW + timedelta(seconds=480)


def test_the_backoff_starts_at_the_poll_and_doubles_up_to_the_cap() -> None:
    settings = AnswerQueueWaitSettings()
    accepted = NOW
    delays: list[float] = []
    now = NOW
    while True:
        decision = next_wait(accepted_at=accepted, first_claimed_at=accepted, now=now, settings=settings)
        if decision.expired:
            break
        delays.append(decision.delay_seconds)
        now += timedelta(seconds=decision.delay_seconds)
    assert delays[:6] == [5.0, 5.0, 10.0, 20.0, 30.0, 30.0]
    assert max(delays) == 30.0
    # The waits end exactly at the deadline: never past it.
    assert now == accepted + timedelta(seconds=480)
    assert sum(delays) == 480.0


def test_past_the_deadline_the_answer_stops_waiting_and_the_last_wait_is_clipped() -> None:
    settings = AnswerQueueWaitSettings()
    accepted = NOW - timedelta(seconds=478)
    clipped = next_wait(accepted_at=accepted, first_claimed_at=accepted, now=NOW, settings=settings)
    assert clipped.expired is False and clipped.delay_seconds == 2.0
    assert next_wait(
        accepted_at=NOW - timedelta(seconds=480), first_claimed_at=None, now=NOW, settings=settings,
    ).expired is True
    assert next_wait(
        accepted_at=NOW - timedelta(seconds=10_000), first_claimed_at=None, now=NOW, settings=settings,
    ).expired is True
