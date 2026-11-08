"""English then Arabic (plan 2026-11-08 A8/G6): the translation port and its check."""

from __future__ import annotations

import asyncio

import pytest

from scr.integrations.raven_answer_pivot import (
    AnswerPivotSettings, pivot_messages, run_answer_pivot, translation_problem,
)
from scr.integrations.raven_chat_service import ModelAnswer
from scr.shared.answer_quality import AnswerQualitySettings
from scr.shared.prompts import pivot

QUALITY = AnswerQualitySettings()
DRAFT = "The cornea refracts light [S1]. It protects the eye [S2]."
ARABIC = "الـ Cornea بتكسر الضوء [S1]. وبتحمي العين [S2]."


def test_the_settings_are_off_by_default_and_bounded():
    defaults = AnswerPivotSettings.from_environment({})
    assert (defaults.language, defaults.enabled, defaults.timeout_seconds, defaults.max_tokens) == ("off", False, 120.0, 2048)
    assert AnswerPivotSettings.from_environment({"RAVEN_ANSWER_PIVOT_LANGUAGE": "en"}).enabled
    for name, value in (("RAVEN_ANSWER_PIVOT_LANGUAGE", "fr"), ("RAVEN_ANSWER_PIVOT_TIMEOUT_SECONDS", "4"),
                        ("RAVEN_ANSWER_PIVOT_TIMEOUT_SECONDS", "421"), ("RAVEN_ANSWER_PIVOT_MAX_TOKENS", "4096")):
        with pytest.raises(ValueError, match=name):
            AnswerPivotSettings.from_environment({name: value})


def test_the_messages_are_the_instruction_then_the_draft_as_data():
    system, user = pivot_messages(DRAFT)
    assert system == ("system", pivot.TRANSLATE_SYSTEM)
    assert user == ("user", "<answer_text>\n" + DRAFT + "\n</answer_text>")


@pytest.mark.parametrize(("translation", "finish", "tokens", "problem"), [
    (ARABIC, "stop", 40, None),
    ("الـ Cornea بتكسر الضوء [S1].", "stop", 40, "labels"),
    (DRAFT, "stop", 40, "script"),
    (ARABIC, "length", 40, "incomplete"),
    (ARABIC, "stop", 8, "incomplete"),
    ("", "stop", None, "labels"),
])
def test_the_translation_check_reads_structure_only(translation, finish, tokens, problem):
    assert translation_problem(DRAFT, translation, finish_reason=finish, output_tokens=tokens, quality=QUALITY) == problem


def _run(result):
    async def generate(**_kwargs):
        if isinstance(result, BaseException):
            raise result
        if result == "slow":
            await asyncio.sleep(1)
        return result

    return asyncio.run(run_answer_pivot(
        generate, draft=DRAFT, messages=pivot_messages(DRAFT), timeout_seconds=0.05, quality=QUALITY,
    ))


def test_a_sound_translation_replaces_the_draft():
    outcome = _run(ModelAnswer(text=ARABIC + "\n", finish_reason="stop", output_tokens=40))
    assert (outcome.status, outcome.text) == ("translated", ARABIC)


@pytest.mark.parametrize(("result", "status"), [
    (ModelAnswer(text=DRAFT, finish_reason="stop", output_tokens=40), "rejected"),
    (RuntimeError("gateway down"), "failed"),
    ("slow", "failed"),
])
def test_the_draft_is_kept_when_the_translation_fails(result, status):
    outcome = _run(result)
    assert (outcome.status, outcome.text) == (status, DRAFT)


def test_the_status_vocabulary_matches_the_decision_and_the_trace():
    from typing import get_args

    from scr.DB.schemas.native_library import PIVOT_STATUSES
    from scr.integrations.raven_answer_pivot import PivotStatus
    from scr.trace_redaction import _ENUMS

    assert set(get_args(PivotStatus)) == set(PIVOT_STATUSES) == set(_ENUMS["pivot_status"])
