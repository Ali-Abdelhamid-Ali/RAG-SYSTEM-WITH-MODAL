"""``check_answer``: the v10 answer measured against its plan, in code only (plan P3)."""
from __future__ import annotations

import json
from uuid import uuid4

import pytest

from scr.shared.answer_check import AnswerCheck, check_answer, record_answer_check, script_of
from scr.shared.prompts import plan as plan_prompts


def _plan(parts: int) -> plan_prompts.QuestionPlan:
    return plan_prompts.parse_question_plan(json.dumps({
        "sub_questions": [{"id": f"q{index}", "text": f"part {index}", "source_labels": ["S1"]} for index in range(1, parts + 1)],
        "diagnosis": {"likely_gap": "", "needs_background": False, "prerequisites": []},
        "strategy": "direct_explain",
        "grounding": "sufficient",
    }), sent_labels=("S1",))


ANSWER = (
    "مقدمة قصيرة [S1].\n"
    "## ما هو Glaucoma؟\nهو تلف في optic nerve [S1][S2].\n"
    "**العلاج**\nيعتمد على خفض الضغط.\n"
)


def test_sections_citations_scripts_and_finish_reason_are_measured() -> None:
    check = check_answer(answer=ANSWER, question="ما هو الجلوكوما وما علاجه؟", plan=_plan(2), finish_reason="stop")
    assert check == AnswerCheck(
        plan_sub_question_count=2, answer_section_count=2, section_citation_counts=(2, 0),
        citation_marker_count=3, question_script="arabic", answer_script="arabic", finish_reason="stop",
    )
    assert check.sections_match_plan is True and check.uncited_section_count == 1 and check.script_matches


def test_a_missing_section_a_language_switch_and_a_cut_answer_are_visible() -> None:
    check = check_answer(answer="## Glaucoma\nOptic nerve damage [S1].", question="ما هو الجلوكوما وما علاجه؟",
                         plan=_plan(2), finish_reason="length")
    assert (check.sections_match_plan, check.script_matches, check.finish_reason) == (False, False, "length")
    assert check.attributes()["answer_script"] == "latin"


def test_without_a_plan_the_section_match_is_unknown_and_not_reported() -> None:
    check = check_answer(answer="plain answer", question="What?", plan=None, finish_reason=None)
    assert check.planned is False and check.sections_match_plan is None and check.finish_reason == "unknown"
    assert "sections_match_plan" not in check.attributes()
    assert check.answer_section_count == 0 and check.section_citation_counts == ()


@pytest.mark.parametrize(("text", "script"), [
    ("ارتفاع ضغط الدم Hypertension", "arabic"),
    ("Hypertension is high blood pressure", "latin"),
    ("12 {{1}} ؟", "none"),
])
def test_the_script_is_the_share_of_arabic_letters(text: str, script: str) -> None:
    assert script_of(text) == script


def test_the_record_emits_the_safe_metric_and_hands_the_check_to_the_trace_sink() -> None:
    from scr.operational_metrics import add_safe_event_observer, remove_safe_event_observer

    recorded, events = [], []

    class Sink:
        def record_answer_check(self, job_id, check, *, run_id=None):
            recorded.append((job_id, check, run_id))

    check = check_answer(answer=ANSWER, question="سؤال", plan=_plan(2), finish_reason="stop")
    job_id, run_id = uuid4(), uuid4()
    observer = lambda payload: events.append(dict(payload))  # noqa: E731
    add_safe_event_observer(observer)
    try:
        record_answer_check(check, job_id=job_id, run_id=run_id, trace_sink=Sink())
    finally:
        remove_safe_event_observer(observer)
    assert recorded == [(job_id, check, run_id)]
    [payload] = [event for event in events if event.get("event") == "answer_check"]
    assert payload["job_id"] == str(job_id) and payload["run_id"] == str(run_id)
    assert payload["plan_sub_question_count"] == 2 and payload["sections_match_plan"] is True
    assert payload["uncited_section_count"] == 1 and payload["script_matches"] is True
    assert payload["question_script"] == "arabic" and payload["finish_reason"] == "stop"
    assert "[redacted]" not in json.dumps(payload, ensure_ascii=False)


def test_a_failing_trace_sink_never_raises() -> None:
    class Broken:
        def record_answer_check(self, *args, **kwargs):
            raise RuntimeError("sink down")

    check = check_answer(answer="x", question="y", plan=None, finish_reason="stop")
    record_answer_check(check, job_id=uuid4(), run_id=None, trace_sink=Broken())
    record_answer_check(check, job_id=uuid4(), run_id=None, trace_sink=None)
