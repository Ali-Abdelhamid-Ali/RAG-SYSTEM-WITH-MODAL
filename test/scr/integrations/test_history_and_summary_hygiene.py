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
    assert cleaned[3].content.count("الجسم النقطي") == 1
    assert all("المصادر" not in item.content for item in cleaned)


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
    answer = " ".join(f"النقطة {n} عن العدسة البلورية وأليافها." for n in range(1, 60))
    cleaned = _without_cited_sources_blocks([Item("user", question), Item("assistant", answer)],
                                            AnswerQualitySettings(history_assistant_max_words=20))
    assert cleaned[0].content == question
    assert cleaned[1].content.endswith(" …") and len(cleaned[1].content) < len(answer) / 4
