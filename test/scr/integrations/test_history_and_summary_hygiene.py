"""What history and summaries feed the next prompt (plan W1, 2026-11-05)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from scr.integrations.raven_chat_service import is_usable_summary
from scr.integrations.raven_job_service import _without_cited_sources_blocks
from scr.shared.answer_quality import AnswerQualitySettings


@dataclass(frozen=True)
class Item:
    role: str
    content: str


def test_history_from_raven_reaches_the_model_without_marks_footer_or_loop():
    history = [
        Item("user", "‏ما الوظيفه الاساسيه لقرنيه العين ؟"),
        Item("assistant", "‏وظيفة القرنية الأساسية هي توجيه الضوء نحو العين.  المصادر: لا توجد"),
        Item("user", "اشرح بالتفصيل"),
        Item("assistant", "منها: 1. القرنية: طبقة شفافة. " + " ".join(
            f"{n}. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة." for n in range(2, 12))),
    ]
    cleaned = _without_cited_sources_blocks(history, AnswerQualitySettings())
    assert cleaned[0].content == "ما الوظيفه الاساسيه لقرنيه العين ؟"
    assert cleaned[1].content == "وظيفة القرنية الأساسية هي توجيه الضوء نحو العين."
    assert cleaned[2] is history[2]
    # 2026-11-08: a looping answer is now left out whole (its prefix is
    # degraded too); the student's question before it stays.
    assert len(cleaned) == 3
    assert all("المصادر" not in item.content for item in cleaned)


def test_the_screenshot_history_reaches_the_model_without_the_copied_loop():
    """Production job 2304dd01 (2026-11-08): the same loop sat twice in history."""

    from test.scr.shared.test_answer_quality import SCREENSHOT_LOOP

    history = [
        Item("user", "يعني ايه ؟"), Item("assistant", "يعني ايه؟"),
        Item("user", "ممكن تشرحلي تشريح العيون و كل مكوناتها بالتفصيل الدقيق"),
        Item("assistant", SCREENSHOT_LOOP + "\n\nمالقيتش الجزء ده في المادة المختارة، فالإجابة دي من المعرفة الطبية العامة للمساعد."),
        Item("user", "يعني ايه عين ؟"), Item("assistant", SCREENSHOT_LOOP),
        Item("user", "ايه هي القرنية؟"), Item("assistant", "الـ Cornea طبقة شفافة في مقدمة العين بتكسر الضوء."),
    ]
    cleaned = _without_cited_sources_blocks(history, AnswerQualitySettings())
    assert [item.role for item in cleaned] == ["user", "user", "user", "user", "assistant"]
    assert all("القزحية" not in item.content for item in cleaned)
    assert cleaned[-1].content.startswith("الـ Cornea")


@pytest.mark.parametrize("summary", ["", "  ", "تمام", "That's correct.", "...", "- -"])
def test_a_summary_with_too_few_words_is_refused(summary):
    # A structural floor (RAVEN_CHAT_SUMMARY_MIN_WORDS), not a list of phrases.
    assert not is_usable_summary(summary)


def test_the_word_floor_is_a_setting():
    assert is_usable_summary("تمام", min_words=1)
    assert not is_usable_summary("Asked about the cornea.", min_words=5)


@pytest.mark.parametrize("summary", [
    "- The student asked about the function of the cornea.\n- Asked for detailed eye anatomy.",
    "- الطالب سأل عن وظيفة القرنية وطلب شرح تشريح العين.",
    "- No topics yet.",
])
def test_a_fact_summary_is_kept(summary):
    assert is_usable_summary(summary)


def test_a_long_earlier_answer_reaches_the_prompt_condensed_but_the_question_whole():
    question = "اشرحلي العدسة البلورية بالتفصيل " * 5
    # Distinct sentences (a repeated one would be cut as a loop first).
    # Distinct sentences of a sound long answer (not a parallel template, which
    # the repetition check would rightly flag).
    answer = " ".join(f"Point {n}: fact number {n} about lens fibre type {n * 7}, zone {n * 3} and protein {n * 11}." for n in range(1, 30))
    # The answer is the newest one; phase 7 (2026-11-10) gives that one its own
    # bound, so this test sets the same small bound for both.
    cleaned = _without_cited_sources_blocks([Item("user", question), Item("assistant", answer)],
                                            AnswerQualitySettings(history_assistant_max_words=20,
                                                                  history_last_answer_max_words=20))
    assert cleaned[0].content == question
    assert cleaned[1].content.endswith(" …") and len(cleaned[1].content) < len(answer) / 4
