"""``InProcessFailedAuthLimiter``: fixed one-minute windows, bounded memory (2026-11-02)."""

from __future__ import annotations

import pytest

from scr.integrations.assistant_mobile.failed_auth_limit import FailedAuthLimiter, InProcessFailedAuthLimiter


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_the_budget_is_per_address_and_per_minute() -> None:
    clock = Clock(120.0)
    limiter = InProcessFailedAuthLimiter(per_minute=2, clock=clock)
    assert isinstance(limiter, FailedAuthLimiter)
    limiter.record_failure("a")
    assert not limiter.throttled("a")
    limiter.record_failure("a")
    assert limiter.throttled("a") and not limiter.throttled("b")
    clock.now += 60
    assert not limiter.throttled("a")


def test_the_dict_is_bounded() -> None:
    limiter = InProcessFailedAuthLimiter(per_minute=1, max_addresses=2, clock=Clock(0.0))
    for address in ("a", "b", "c"):
        limiter.record_failure(address)
    assert list(limiter._windows) == ["b", "c"]


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_a_bad_budget_is_refused(value) -> None:
    with pytest.raises(ValueError):
        InProcessFailedAuthLimiter(per_minute=value)
