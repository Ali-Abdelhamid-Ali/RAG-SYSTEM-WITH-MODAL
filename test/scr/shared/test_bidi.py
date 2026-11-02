"""``isolate_ltr_runs``: an Arabic answer with English terms displays in order (plan P3)."""
from __future__ import annotations

import pytest

from scr.shared.bidi import BIDI_ISOLATION_ENABLED_ENV, LRI, PDI, RLM, BidiSettings, isolate_ltr_runs


def _show(text: str) -> str:
    return text.replace(LRI, "<").replace(PDI, ">").replace(RLM, "~")


def test_every_ltr_run_of_an_arabic_answer_is_isolated_and_the_message_opens_with_rlm() -> None:
    text = "الـ Myocardial infarction (MI) هو موت خلايا {{1}} عند 37 °C و10% من 5 mg/dL."
    assert _show(isolate_ltr_runs(text)) == (
        "~الـ <Myocardial infarction (MI)> هو موت خلايا <{{1}}> عند <37 °C> و<10%> من <5 mg/dL>."
    )


def test_a_parenthesised_english_term_keeps_its_brackets_inside_the_run() -> None:
    assert _show(isolate_ltr_runs("يقلل (glycated hemoglobin) بسرعة")) == "~يقلل <(glycated hemoglobin)> بسرعة"
    assert _show(isolate_ltr_runs("يقلل HbA1c (glycated hemoglobin).")) == "~يقلل <HbA1c (glycated hemoglobin)>."


def test_the_sources_block_line_is_isolated_like_the_answer() -> None:
    text = "القلب يضخ الدم {{1}}.\n\nالمصادر:\n• {{1}}Gray's Anatomy — ص 44"
    assert _show(isolate_ltr_runs(text)).splitlines() == [
        "~القلب يضخ الدم <{{1}}>.", "", "المصادر:", "• <{{1}}Gray's Anatomy> — ص <44>",
    ]


def test_markdown_headings_bullets_numbers_and_emphasis_stay_intact() -> None:
    text = "## التعريف\n1. اسم الدواء **Aspirin**\n- الجرعة 75 mg\n> ملاحظة"
    assert _show(isolate_ltr_runs(text)).splitlines() == [
        "## ~التعريف", "1. اسم الدواء **<Aspirin>**", "- الجرعة <75 mg>", "> ملاحظة",
    ]


def test_an_arabic_answer_opening_with_an_english_heading_is_still_arabic() -> None:
    text = "## Hypertension\nارتفاع ضغط الدم مرض مزمن يصيب الشرايين ويحتاج إلى متابعة دائمة"
    assert _show(isolate_ltr_runs(text)).splitlines()[0] == "## ~<Hypertension>"


@pytest.mark.parametrize("text", [
    "Hypertension is high blood pressure {{1}}.\n\nالمصادر:\n• {{1}}Book — ص 44",
    "The cornea is avascular. [S1]",
    "",
    "12345 {{1}}",
])
def test_english_and_neutral_text_is_returned_unchanged(text: str) -> None:
    assert isolate_ltr_runs(text) == text


@pytest.mark.parametrize("text", [
    "الـ Myocardial infarction (MI) هو موت خلايا {{1}}.\n\nالمصادر:\n• {{1}}Book — ص 44",
    "## Hypertension\nارتفاع ضغط الدم مرض مزمن يصيب الشرايين ويحتاج إلى متابعة دائمة",
    "1. اسم الدواء **Aspirin** يقلل HbA1c (glycated hemoglobin).",
])
def test_a_second_pass_never_double_wraps(text: str) -> None:
    once = isolate_ltr_runs(text)
    assert isolate_ltr_runs(once) == once
    assert once.count(RLM) == 1 and once.count(LRI) == once.count(PDI)
    assert once.replace(LRI, "").replace(PDI, "").replace(RLM, "") == text, "only marks are added"


def test_the_setting_defaults_on_and_off_returns_the_text_unchanged() -> None:
    text = "القلب {{1}}"
    assert BidiSettings.from_environment({}).enabled is True
    assert BidiSettings.from_environment({BIDI_ISOLATION_ENABLED_ENV: "false"}).present(text) == text
    assert BidiSettings().present(text) == isolate_ltr_runs(text)
    with pytest.raises(RuntimeError):
        BidiSettings.from_environment({BIDI_ISOLATION_ENABLED_ENV: "yes"})
