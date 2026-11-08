"""One regeneration of a degenerate answer (plan 2026-11-08, phase 3)."""

from __future__ import annotations

import pytest

from scr.DB.schemas.native_library import REGENERATION_REASONS, NativeAnswerDecision
from scr.integrations.raven_chat_service import SamplingProfile
from scr.shared.answer_quality import AnswerQualitySettings
from test.scr.integrations.test_raven_job_service import _run_m53_library_answer
from test.scr.shared.test_answer_quality import SCREENSHOT_LOOP

QUALITY = AnswerQualitySettings(regeneration_timeout_seconds=5)
RETRY = SamplingProfile(name="retry", temperature=0.7, top_p=0.8, top_k=20, repetition_penalty=1.1)
SOUND = "الـ Cornea طبقة شفافة في مقدمة العين، بتكسر الضوء وبتحمي العين من الأتربة."


def _run(monkeypatch, answers, **kwargs):
    kwargs.setdefault("mode", "plain")
    return _run_m53_library_answer(
        monkeypatch, raw=answers, question="اشرحلي القرنية", answer_quality=QUALITY, retry_sampling=RETRY, **kwargs,
    )


def _decision(run):
    [(_method, payload)] = run.persisted
    return payload["content"], payload["answer_decision"]


def test_a_repetitive_answer_is_regenerated_once_with_the_retry_profile(monkeypatch):
    run = _run(monkeypatch, [SCREENSHOT_LOOP, SOUND])
    assert len(run.generated) == 2
    first, second = run.generated
    assert "sampling" not in first and second["sampling"] == RETRY and second["on_delta"] is None
    assert second["invocation"].run_id != first["invocation"].run_id
    content, decision = _decision(run)
    assert content.startswith(SOUND) and decision.regeneration_reason == "repetitive"
    # The generation was started once; the second call is not a new start.
    assert [method for method, _ in run.calls].count("mark_generation_started") == 1


def test_an_echo_of_the_question_is_regenerated(monkeypatch):
    run = _run(monkeypatch, ["اشرحلي القرنية", SOUND])
    content, decision = _decision(run)
    assert content.startswith(SOUND) and decision.regeneration_reason == "echo"


def test_a_sound_answer_is_never_regenerated(monkeypatch):
    run = _run(monkeypatch, [SOUND])
    content, decision = _decision(run)
    assert len(run.generated) == 1 and decision.regeneration_reason is None


def test_when_the_second_is_not_better_the_first_is_kept(monkeypatch):
    run = _run(monkeypatch, [SCREENSHOT_LOOP, ""])
    content, decision = _decision(run)
    assert len(run.generated) == 2 and "القزحية" in content and decision.regeneration_reason == "repetitive"


def test_a_failed_second_call_keeps_the_first_answer(monkeypatch):
    run = _run(monkeypatch, [SCREENSHOT_LOOP, RuntimeError("gateway down")])
    content, decision = _decision(run)
    assert "القزحية" in content and decision.regeneration_reason == "repetitive"


def test_no_regeneration_without_time_left(monkeypatch):
    run = _run_m53_library_answer(
        monkeypatch, raw=[SCREENSHOT_LOOP, SOUND], question="اشرحلي القرنية", mode="plain",
        answer_quality=AnswerQualitySettings(regeneration_timeout_seconds=120), retry_sampling=RETRY,
    )
    assert len(run.generated) == 1 and _decision(run)[1].regeneration_reason is None


def test_no_regeneration_when_switched_off_or_without_a_profile(monkeypatch):
    off = _run_m53_library_answer(
        monkeypatch, raw=[SCREENSHOT_LOOP, SOUND], question="اشرحلي القرنية", mode="plain",
        answer_quality=AnswerQualitySettings(regeneration_enabled=False, regeneration_timeout_seconds=5), retry_sampling=RETRY,
    )
    assert len(off.generated) == 1
    no_profile = _run_m53_library_answer(
        monkeypatch, raw=[SCREENSHOT_LOOP, SOUND], question="اشرحلي القرنية", mode="plain", answer_quality=QUALITY,
    )
    assert len(no_profile.generated) == 1


def test_an_image_answer_is_never_regenerated(monkeypatch):
    run = _run(monkeypatch, ["Describe", "Describe again"], mode="image")
    assert len(run.generated) == 1


def test_the_reason_vocabulary_matches_the_quality_module():
    from typing import get_args

    from scr.shared.answer_quality import DegenerateReason
    from scr.trace_redaction import _ENUMS

    assert set(get_args(DegenerateReason)) == set(REGENERATION_REASONS) == set(_ENUMS["regeneration_reason"])


def test_the_reason_round_trips_in_the_decision_json_and_is_validated():
    import dataclasses

    from test.scr.integrations.test_raven_job_service import _run_m53_library_answer as _  # noqa: F401

    base = NativeAnswerDecision.from_canonical_json(NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable", valid_citation_count=0,
        unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable", fallback_status="none",
        prompt_version="raven-native-answer-v2", cited_sentence_count=0, answer_sentence_count=1,
        sentence_count_overflow=False,
    ).canonical_json)
    regenerated = dataclasses.replace(base, regeneration_reason="echo")
    assert NativeAnswerDecision.from_canonical_json(regenerated.canonical_json).regeneration_reason == "echo"
    assert "regeneration_reason" not in base.canonical_json
    with pytest.raises(ValueError):
        dataclasses.replace(base, regeneration_reason="other")


# --- plan 2026-11-08 A3 (G2): an answer the model stopped too early ----------------

def _answer(text, tokens, finish="stop"):
    from scr.integrations.raven_chat_service import ModelAnswer

    return ModelAnswer(text=text, finish_reason=finish, output_tokens=tokens)


INTRO = "عضلات العين الخارجية هي:"
FULL = "عضلات العين الخارجية ست: Superior rectus وInferior rectus وMedial rectus وLateral rectus والمائلتان."


def test_an_answer_stopped_after_its_opening_line_is_regenerated(monkeypatch):
    run = _run(monkeypatch, [_answer(INTRO, 8), _answer(FULL, 64)])
    content, decision = _decision(run)
    assert len(run.generated) == 2 and content.startswith(FULL)
    assert decision.regeneration_reason == "incomplete" and decision.answer_incomplete is False


def test_both_stopped_early_keeps_the_longer_and_records_it_incomplete(monkeypatch):
    run = _run(monkeypatch, [_answer(INTRO, 8), _answer(INTRO + " Superior rectus", 14)])
    content, decision = _decision(run)
    assert "Superior rectus" in content and decision.answer_incomplete is True


def test_a_shorter_second_early_stop_keeps_the_first(monkeypatch):
    run = _run(monkeypatch, [_answer(INTRO + " Superior rectus", 14), _answer(INTRO, 8)])
    content, decision = _decision(run)
    assert "Superior rectus" in content and decision.regeneration_reason == "incomplete"


@pytest.mark.parametrize("answer", [_answer(FULL, 21), _answer(INTRO, 8, finish="length"), _answer(INTRO, None)])
def test_a_long_enough_a_length_cut_or_an_unknown_count_is_not_incomplete(monkeypatch, answer):
    run = _run(monkeypatch, [answer])
    _content, decision = _decision(run)
    assert len(run.generated) == 1 and decision.regeneration_reason is None
    assert decision.answer_incomplete is (None if answer.output_tokens is None else False)


def test_a_social_reply_is_never_checked_for_completeness(monkeypatch):
    import json

    turn = json.dumps({"turn_type": "social", "refers_to_attachment": False, "refers_to_selected_material": False})
    run = _run(monkeypatch, [_answer("أهلًا!", 3)], turn=turn)
    _content, decision = _decision(run)
    assert len(run.generated) == 1 and decision.answer_incomplete is None


def test_the_incomplete_flag_round_trips_and_is_optional():
    import dataclasses

    base = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable", valid_citation_count=0,
        unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable", fallback_status="none",
        prompt_version="raven-native-answer-v2", cited_sentence_count=0, answer_sentence_count=1,
        sentence_count_overflow=False,
    )
    assert "answer_incomplete" not in base.canonical_json
    flagged = dataclasses.replace(base, answer_incomplete=True, regeneration_reason="incomplete")
    assert NativeAnswerDecision.from_canonical_json(flagged.canonical_json).answer_incomplete is True
    with pytest.raises(ValueError):
        dataclasses.replace(base, answer_incomplete="yes")
