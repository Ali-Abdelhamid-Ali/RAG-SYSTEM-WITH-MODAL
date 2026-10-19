"""Environment integer parsing boundaries for API settings."""

from __future__ import annotations

import pytest

from scr.helper import _integer


def test_integer_uses_default_for_absent_or_blank_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SYNTHETIC_LIMIT", raising=False)
    assert _integer("SYNTHETIC_LIMIT", 7) == 7
    monkeypatch.setenv("SYNTHETIC_LIMIT", "  ")
    assert _integer("SYNTHETIC_LIMIT", 7) == 7


def test_integer_accepts_bounds_including_explicit_zero_when_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYNTHETIC_LIMIT", "0")
    assert _integer("SYNTHETIC_LIMIT", 7, minimum=0) == 0
    monkeypatch.setenv("SYNTHETIC_LIMIT", "12")
    assert _integer("SYNTHETIC_LIMIT", 7, minimum=10) == 12


@pytest.mark.parametrize("value", ["invalid", "1.5"])
def test_integer_rejects_non_integer_environment_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SYNTHETIC_LIMIT", value)
    with pytest.raises(RuntimeError, match="SYNTHETIC_LIMIT must be an integer"):
        _integer("SYNTHETIC_LIMIT", 7)


def test_integer_rejects_values_below_the_declared_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYNTHETIC_LIMIT", "-1")
    with pytest.raises(RuntimeError, match="at least 0"):
        _integer("SYNTHETIC_LIMIT", 7, minimum=0)
