"""The question's language read from its script, and the language rule (plan 2026-11-08 A5/A7)."""

from __future__ import annotations

import pytest

from scr.shared.language import language_rule, latin_search_text, question_language, with_language_rule


@pytest.mark.parametrize(("text", "language"), [
    ("يعني ايه ؟", "ar"), ("لول وجه مين 😂", "ar"), ("What is the cornea?", "en"), ("ok", "en"),
    ("ما هو glaucoma؟", "ar"), ("", "en"),
])
def test_the_language_is_the_script_of_the_message(text, language):
    assert question_language(text) == language


def test_the_rule_names_the_language_and_keeps_terms_in_english():
    assert language_rule("ar") == "(No image was sent with this message.) Reply only in Arabic, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English."
    assert language_rule("en") == "(No image was sent with this message.) Reply only in English, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English."
    with pytest.raises(ValueError):
        language_rule("fr")  # type: ignore[arg-type]


def test_the_rule_closes_the_turn_and_an_explicit_language_wins():
    from scr.shared.language import LANGUAGE_RULE_HEADER

    # Harness² L2 (2026-11-09): a labelled line just before the question.
    assert with_language_rule("ما هي القرنية؟  ", question="ما هي القرنية؟") == (
        LANGUAGE_RULE_HEADER + language_rule("ar") + "\nما هي القرنية؟"
    )
    assert (LANGUAGE_RULE_HEADER + language_rule("en")) in with_language_rule("ما هي القرنية؟", question="ما هي القرنية؟", language="en")


@pytest.mark.parametrize(("text", "expected"), [
    ("  myopia   vs hyperopia ", "myopia vs hyperopia"), ("قصر النظر", None), ("myopia قصر", None), ("", None),
    ("123 456", None), (None, None), ("x" * 301, None), ("a\x01b", None),
])
def test_a_search_rewrite_is_usable_only_in_latin_script_within_its_bound(text, expected):
    assert latin_search_text(text, max_chars=300) == expected
