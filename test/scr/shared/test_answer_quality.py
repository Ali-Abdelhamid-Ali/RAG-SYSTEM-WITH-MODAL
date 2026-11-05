"""Loop, lead-in and mark helpers, on the answers production returned (2026-11-05)."""

from __future__ import annotations

import pytest

from scr.shared.answer_quality import (
    AnswerQualitySettings,
    check_loop,
    remove_presentation_marks,
    truncate_loop,
)

#: rag_chat_jobs 1nqjs7t0kg (2026-11-05 11:06, finish_reason=length).
NUMBERED_LOOP = "تشريح العين يشمل عدة أجزاء، منها:\n1. القرنية: وهي طبقة شفافة تغطي الجزء الأمامي من العين.\n" + "\n".join(
    f"{n}. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة والجسم النقطي." for n in range(2, 21)
)
#: rag_chat_jobs a0tqbi1su7 (2026-11-05 11:21): the loop inside running prose.
PROSE_LOOP = (
    "العين هي عضو حسي يُستخدم في الرؤية. وتتكون العين من جزئين: جزء خارجي وجزء داخلي. "
    + 'الجزء الداخلي يُعرف باسم "الجسم البصري" ويتكون من جزء خارجي يُعرف باسم "الجسم البصري" وجزء داخلي. ' * 6
)


def test_the_numbered_loop_is_cut_before_its_first_repeat_and_keeps_its_lines():
    text, cut = truncate_loop(NUMBERED_LOOP)
    assert cut
    assert text.endswith("2. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة والجسم النقطي.")
    assert text.count("الجسم النقطي:") == 1
    assert "\n1. القرنية" in text


def test_the_prose_loop_is_cut_to_one_occurrence():
    text, cut = truncate_loop(PROSE_LOOP)
    assert cut
    assert text.count('الجزء الداخلي يُعرف باسم "الجسم البصري"') == 1
    assert not check_loop(text).looping


def test_a_clean_answer_is_returned_unchanged():
    clean = "القرنية طبقة شفافة في مقدمة العين.\nتكسر الضوء وتحمي العين.\n\nالمصادر: لا توجد"
    assert truncate_loop(clean) == (clean, False)


def test_a_list_with_a_repeated_short_phrase_is_not_a_loop():
    text = "\n".join(f"{n}. Muscle {name}: moves the eye {direction}." for n, (name, direction) in enumerate(
        [("superior rectus", "up"), ("inferior rectus", "down"), ("medial rectus", "in"), ("lateral rectus", "out")], 1
    ))
    assert not check_loop(text).looping
    assert truncate_loop(text) == (text, False)


def test_every_presentation_mark_is_removed():
    assert remove_presentation_marks("‏القرنية ⁦Cornea⁩ ‎{{1}}﻿") == "القرنية Cornea {{1}}"


def test_settings_read_and_bound_the_environment():
    assert AnswerQualitySettings.from_environment({}) == AnswerQualitySettings(8, 3)
    assert AnswerQualitySettings.from_environment({"RAVEN_ANSWER_LOOP_NGRAM_WORDS": "6",
                                                   "RAVEN_ANSWER_LOOP_MIN_REPEATS": "4"}) == AnswerQualitySettings(6, 4)
    with pytest.raises(ValueError):
        AnswerQualitySettings.from_environment({"RAVEN_ANSWER_LOOP_MIN_REPEATS": "1"})
    with pytest.raises(ValueError):
        AnswerQualitySettings.from_environment({"RAVEN_ANSWER_LOOP_NGRAM_WORDS": "x"})


def test_an_earlier_answer_is_condensed_to_whole_sentences():
    from scr.shared.answer_quality import condense_to_words

    long_answer = " ".join(f"Point {n} about the lens and its fibres." for n in range(1, 30))
    condensed = condense_to_words(long_answer, max_words=20)
    assert condensed.endswith(" …") and condensed.startswith("Point 1 about") and "Point 3 " not in condensed
    assert condense_to_words("Short answer.", max_words=12) == "Short answer."
    assert condense_to_words(long_answer, max_words=0) == long_answer


def test_the_history_limit_is_a_bounded_setting():
    assert AnswerQualitySettings.from_environment({}).history_assistant_max_words == 80
    assert AnswerQualitySettings.from_environment({"RAVEN_HISTORY_ASSISTANT_MAX_WORDS": "0"}).history_assistant_max_words == 0
    with pytest.raises(ValueError):
        AnswerQualitySettings.from_environment({"RAVEN_HISTORY_ASSISTANT_MAX_WORDS": "-1"})
