"""``RAVEN_PROMPT_SYSTEM`` and the plan-call bounds: one typed setting schema."""
from __future__ import annotations

import pytest

from scr.shared.prompts.settings import PromptSystemSettings


def test_the_default_is_v9_without_a_plan() -> None:
    settings = PromptSystemSettings.from_environment({})
    assert settings == PromptSystemSettings()
    assert (settings.system, settings.plan_max_tokens, settings.plan_timeout_seconds) == ("v9", 400, 45.0)
    assert settings.plans_questions is False


def test_v10_and_the_bounds_are_read_from_the_environment() -> None:
    settings = PromptSystemSettings.from_environment({
        "RAVEN_PROMPT_SYSTEM": " V10 ", "RAVEN_PROMPT_PLAN_MAX_TOKENS": "300", "RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "20",
    })
    assert (settings.system, settings.plan_max_tokens, settings.plan_timeout_seconds) == ("v10", 300, 20.0)
    assert settings.plans_questions is True


def test_blank_values_keep_their_defaults() -> None:
    assert PromptSystemSettings.from_environment({
        "RAVEN_PROMPT_SYSTEM": "", "RAVEN_PROMPT_PLAN_MAX_TOKENS": " ", "RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "",
    }) == PromptSystemSettings()


@pytest.mark.parametrize("environ", [
    {"RAVEN_PROMPT_SYSTEM": "v8"},
    {"RAVEN_PROMPT_SYSTEM": "v11"},
    {"RAVEN_PROMPT_PLAN_MAX_TOKENS": "many"},
    {"RAVEN_PROMPT_PLAN_MAX_TOKENS": "63"},
    {"RAVEN_PROMPT_PLAN_MAX_TOKENS": "1025"},
    {"RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "0.5"},
    {"RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "121"},
    {"RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "nan"},
    {"RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS": "soon"},
])
def test_an_invalid_value_refuses_to_start(environ: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="RAVEN_PROMPT_"):
        PromptSystemSettings.from_environment(environ)


def test_a_direct_construction_is_validated_too() -> None:
    with pytest.raises(ValueError):
        PromptSystemSettings(system="v10", plan_max_tokens=True)  # type: ignore[arg-type]


def test_an_image_question_carries_no_history_unless_switched_on() -> None:
    """2026-11-03 (owner): an earlier "normal" answer about another image was copied."""
    assert PromptSystemSettings().image_history is False
    assert PromptSystemSettings.from_environment({"RAVEN_IMAGE_QUESTION_HISTORY_ENABLED": "true"}).image_history is True
    assert PromptSystemSettings.from_environment({"RAVEN_IMAGE_QUESTION_HISTORY_ENABLED": " FALSE "}).image_history is False
    with pytest.raises(ValueError, match="RAVEN_IMAGE_QUESTION_HISTORY_ENABLED"):
        PromptSystemSettings.from_environment({"RAVEN_IMAGE_QUESTION_HISTORY_ENABLED": "yes"})
