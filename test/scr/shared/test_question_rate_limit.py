"""``QuestionRateLimitSettings`` (R5): one limit for both channels, read once, with the mobile names as fallback."""

from __future__ import annotations

import pytest

from scr.shared.question_rate_limit import QuestionRateLimitSettings


def test_the_defaults_are_ten_questions_per_five_minutes() -> None:
    settings = QuestionRateLimitSettings.from_environment({})
    assert (settings.limit_per_window, settings.window_seconds) == (10, 300)
    assert settings.notice() == "وصلت لحد الأسئلة: 10 أسئلة كل 5 دقايق. استنى شوية وابعت تاني."


def test_the_new_names_win_over_the_old_mobile_ones() -> None:
    settings = QuestionRateLimitSettings.from_environment({
        "RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW": "4", "RAVEN_STUDENT_RATE_WINDOW_SECONDS": "60",
        "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW": "9", "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS": "900",
    })
    assert (settings.limit_per_window, settings.window_seconds) == (4, 60)
    assert settings.notice() == "وصلت لحد الأسئلة: 4 أسئلة كل دقيقة. استنى شوية وابعت تاني."


def test_an_existing_mobile_environment_keeps_its_numbers_for_both_channels() -> None:
    settings = QuestionRateLimitSettings.from_environment({
        "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW": "7", "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS": "90",
    })
    assert (settings.limit_per_window, settings.window_seconds) == (7, 90)
    assert settings.notice().endswith("7 أسئلة كل 90 ثانية. استنى شوية وابعت تاني.")


@pytest.mark.parametrize(("name", "value"), [
    ("RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW", "0"),
    ("RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW", "1001"),
    ("RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW", "2.5"),
    ("RAVEN_STUDENT_RATE_WINDOW_SECONDS", "0"),
    ("RAVEN_STUDENT_RATE_WINDOW_SECONDS", "86401"),
    ("ASSISTANT_MOBILE_RATE_WINDOW_SECONDS", "-5"),
])
def test_a_bad_value_refuses_startup_naming_the_variable(name, value) -> None:
    with pytest.raises(RuntimeError, match=name):
        QuestionRateLimitSettings.from_environment({name: value})


def test_the_dataclass_checks_its_own_ranges() -> None:
    with pytest.raises(RuntimeError, match="RAVEN_STUDENT_RATE_LIMIT_PER_WINDOW"):
        QuestionRateLimitSettings(limit_per_window=True)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="RAVEN_STUDENT_RATE_WINDOW_SECONDS"):
        QuestionRateLimitSettings(window_seconds=0)
