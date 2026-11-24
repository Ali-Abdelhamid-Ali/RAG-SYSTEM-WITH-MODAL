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


#: Production job 2304dd01 (2026-11-08), copied from two earlier identical answers.
SCREENSHOT_LOOP = (
    'العين هي عضو حسي يُستخدم في الرؤية. وتتكون العين من جزئين: جزء خارجي وجزء داخلي. الجزء الخارجي يُعرف '
    'باسم "القزحية" ويتكون من جزء خارجي يُعرف باسم "القزحية" وجزء داخلي يُعرف باسم "القرنية". الجزء الداخلي '
    'يُعرف باسم "الجسم البصري" ويتكون من جزء خارجي يُعرف باسم "الجسم البصري" وجزء داخلي يُعرف باسم "الجسم البصري".'
)
SOUND_LISTS = (
    "The extraocular muscles are:\n1. Superior rectus: moves the eye up.\n2. Inferior rectus: moves the eye down.\n"
    "3. Medial rectus: moves the eye in.\n4. Lateral rectus: moves the eye out.\n"
    "5. Superior oblique: rotates the eye down and out.\n6. Inferior oblique: rotates the eye up and out.",
    "عضلات العين الخارجية ست عضلات:\n1. الـ Superior rectus: بتحرك العين لفوق.\n2. الـ Inferior rectus: بتحرك العين لتحت.\n"
    "3. الـ Medial rectus: بتحرك العين للداخل.\n4. الـ Lateral rectus: بتحرك العين للخارج.",
)


def test_arabic_diacritics_stay_inside_their_word():
    from scr.shared.answer_quality import _words

    assert _words("يُعرف باسمِ الجسمُ") == ["يعرف", "باسم", "الجسم"]
    assert _words("يُعرف") == _words("يعرف")


def test_the_repetition_rate_is_seq_rep_n():
    from scr.shared.answer_quality import repetition_rate

    assert repetition_rate("a b c d", ngram_words=2) == 0.0
    assert repetition_rate("a b a b a b", ngram_words=2) == pytest.approx(1 - 2 / 5)
    assert repetition_rate("", ngram_words=4) == 0.0


def test_the_screenshot_loop_is_degenerate_and_sound_lists_are_not():
    from scr.shared.answer_quality import degenerate_history_answer

    settings = AnswerQualitySettings()
    assert degenerate_history_answer(SCREENSHOT_LOOP, question="اشرح تشريح العين", settings=settings) == "repetitive"
    for text in SOUND_LISTS:
        assert degenerate_history_answer(text, question="List the extraocular muscles", settings=settings) is None


@pytest.mark.parametrize(("question", "answer"), [("يعني ايه ؟", "يعني ايه؟"), ("لول وجه مين 😂", "لول وجه مين")])
def test_an_answer_that_adds_nothing_to_its_question_is_an_echo(question, answer):
    from scr.shared.answer_quality import degenerate_history_answer

    assert degenerate_history_answer(answer, question=question, settings=AnswerQualitySettings()) == "echo"


def test_a_short_real_reply_is_kept():
    from scr.shared.answer_quality import degenerate_history_answer

    assert degenerate_history_answer("You're welcome", question="شكرا", settings=AnswerQualitySettings()) is None
    assert degenerate_history_answer("", question="x", settings=AnswerQualitySettings()) == "empty"


def test_the_history_limits_are_bounded_settings():
    settings = AnswerQualitySettings.from_environment({})
    assert (settings.history_max_repetition_rate, settings.history_repetition_ngram_words,
            settings.history_echo_min_new_words) == (0.11, 4, 1)
    for name, value in (("RAVEN_HISTORY_MAX_REPETITION_RATE", "0"), ("RAVEN_HISTORY_MAX_REPETITION_RATE", "x"),
                        ("RAVEN_HISTORY_REPETITION_NGRAM_WORDS", "1"), ("RAVEN_HISTORY_ECHO_MIN_NEW_WORDS", "-1")):
        with pytest.raises(ValueError):
            AnswerQualitySettings.from_environment({name: value})


# --- plan 2026-11-08 A3 (G2): ``incomplete`` from the call's own facts ----------------

from scr.shared.answer_quality import AnswerQualitySettings as _Quality, degenerate_answer as _degenerate_answer, incomplete_answer  # noqa: E402


@pytest.mark.parametrize("tokens", [8, 11, 14, 19])
def test_the_four_production_early_stops_are_incomplete(tokens):
    """VALIDATION-20261108 §2: acc480c9 (19), c5b77336 (8), cd5aa519 (14), 11795cfd (11)."""

    assert incomplete_answer("stop", tokens, _Quality()) == "incomplete"


@pytest.mark.parametrize(("finish", "tokens"), [("stop", 20), ("stop", 21), ("length", 8), ("stop", None), (None, 8)])
def test_a_sound_short_answer_a_length_cut_or_unknown_facts_are_not_incomplete(finish, tokens):
    assert incomplete_answer(finish, tokens, _Quality()) is None


def test_the_floor_is_a_bounded_setting_and_zero_is_off():
    assert incomplete_answer("stop", 8, _Quality(answer_min_complete_tokens=0)) is None
    assert _Quality.from_environment({"RAVEN_ANSWER_MIN_COMPLETE_TOKENS": "30"}).answer_min_complete_tokens == 30
    assert _Quality.from_environment({}).answer_min_complete_tokens == 20
    for bad in ("-1", "257"):
        with pytest.raises(ValueError, match="RAVEN_ANSWER_MIN_COMPLETE_TOKENS"):
            _Quality.from_environment({"RAVEN_ANSWER_MIN_COMPLETE_TOKENS": bad})


def test_degenerate_answer_reads_the_text_first_then_the_call_facts():
    settings = _Quality()
    assert _degenerate_answer("عضلات العين الخارجية هي:", question="عدّد عضلات العين", settings=settings,
                              finish_reason="stop", output_tokens=8) == "incomplete"
    assert _degenerate_answer("", question="q", settings=settings, finish_reason="stop", output_tokens=1) == "empty"
    assert _degenerate_answer("عضلات العين الخارجية هي:", question="عدّد عضلات العين", settings=settings) is None


# --- Harness² L10 (2026-11-10): letters of a third script ----------------------

from scr.shared.answer_quality import foreign_script_letters  # noqa: E402


@pytest.mark.parametrize(("text", "expected"), [
    ("التهاب вековых", 7),            # production 11:19
    ("الحشرة 苍蝇", 2),                # sd065
    ("שלום", 4),
    ("β-blocker و α-agonist بجرعة 5 µg", 0),  # Greek symbols and the micro sign
    ("Myopia قصر النظر", 0),
    ("ﻻ يوجد", 0),                    # Arabic presentation form
])
def test_foreign_letters_are_read_from_unicode(text, expected):
    assert foreign_script_letters(text) == expected


def test_a_third_script_is_a_reason_to_regenerate_once():
    settings = _Quality()
    answer = "التهاب الملتحمة هو التهاب вековых العين ويسبب احمرارًا وإفرازات وحكة شديدة."
    assert _degenerate_answer(answer, question="ايه هو التهاب الملتحمة؟", settings=settings) == "foreign_script"
    clean = "التهاب الملتحمة (Conjunctivitis) هو التهاب يسبب احمرارًا وإفرازات وحكة."
    assert _degenerate_answer(clean, question="ايه هو التهاب الملتحمة؟", settings=settings) is None
    off = _Quality(answer_max_foreign_letters=-1)
    assert _degenerate_answer(answer, question="ايه هو التهاب الملتحمة؟", settings=off) is None
    with pytest.raises(ValueError, match="RAVEN_ANSWER_MAX_FOREIGN_LETTERS"):
        _Quality(answer_max_foreign_letters=-2)
    assert _Quality.from_environment({"RAVEN_ANSWER_MAX_FOREIGN_LETTERS": "3"}).answer_max_foreign_letters == 3


def test_a_citation_run_keeps_each_label_once_in_first_order() -> None:
    """Plan 2026-11-11 wave 4.2b."""
    from scr.shared.answer_quality import merge_citation_runs

    text, removed = merge_citation_runs("Myopia is near sight [S1][S2][S1][S2][S1]. Lenses help [S3] [S3] here.")
    assert text == "Myopia is near sight [S1][S2]. Lenses help [S3] here."
    assert removed == 4
    assert merge_citation_runs("one [S1] two [S1].") == ("one [S1] two [S1].", 0)


def test_only_a_closing_paragraph_with_no_new_word_is_cut() -> None:
    """Plan 2026-11-11 wave 4.2a."""
    from scr.shared.answer_quality import AnswerQualitySettings, trim_trailing_echo

    question = "ما هو قصر النظر؟"
    answer = "قصر النظر خطأ انكساري يجعل الأجسام البعيدة غير واضحة [S1].\nما هو قصر النظر؟"
    assert trim_trailing_echo(answer, question) == ("قصر النظر خطأ انكساري يجعل الأجسام البعيدة غير واضحة [S1].", True)
    kept = "قصر النظر خطأ انكساري [S1].\nويُعالج قصر النظر بالنظارات."
    assert trim_trailing_echo(kept, question) == (kept, False)
    assert trim_trailing_echo(question, question) == (question, False)   # never empties an answer
    defaults = AnswerQualitySettings()
    assert not defaults.trim_trailing_echo and not defaults.merge_citation_runs


def test_the_image_language_line_goes_before_the_students_words_only_when_on() -> None:
    """Plan 2026-11-11 wave 4.4."""
    from types import SimpleNamespace

    from scr.integrations.raven_job_service import _image_question_text
    from scr.shared.language import LANGUAGE_RULE_HEADER

    question = "ايه اللي في الأشعة دي؟"
    assert _image_question_text(question, SimpleNamespace(image_language_line=False)) == question
    with_line = _image_question_text(question, SimpleNamespace(image_language_line=True))
    assert with_line.startswith(LANGUAGE_RULE_HEADER) and with_line.endswith(question)
    assert "No image" not in with_line


def test_an_answer_that_copied_the_prompt_format_example_is_regenerated_once() -> None:
    """2026-11-19 judge round: "يُعرَّف X بأنه Y" came back as a whole answer (2-3 in 520)."""
    from scr.shared.answer_quality import AnswerQualitySettings, copies_format_example, degenerate_answer
    from scr.shared.prompts.answer import FORMAT_EXAMPLES

    copied = "يُعرَّف X بأنه Y {{1}}. يُستخدم هذا المصطلح في مجالات مختلفة مثل الطب والهندسة والرياضيات."
    assert copies_format_example(copied, FORMAT_EXAMPLES)
    assert copies_format_example("X is defined as Y [S2]. It is used widely.", FORMAT_EXAMPLES)
    # The shape of the example with real content is an ordinary answer.
    real = "يُعرَّف قصر النظر بأنه خطأ انكساري يجعل الأشياء البعيدة غير واضحة [S1]."
    assert not copies_format_example(real, FORMAT_EXAMPLES)
    settings = AnswerQualitySettings()
    assert degenerate_answer(copied, question="لخّصلي الملف ده", settings=settings) == "template_echo"
    assert degenerate_answer(real, question="ما هو قصر النظر؟", settings=settings) is None
    off = AnswerQualitySettings.from_environment({"RAVEN_ANSWER_TEMPLATE_ECHO_ENABLED": "false"})
    assert degenerate_answer(copied, question="لخّصلي الملف ده", settings=off) is None
