"""The language of a student's message, read from its script (plan 2026-11-08 A5/G3).

One rule for every path, replacing three copies of the same regex: a message
written with any Arabic-script letter is answered in Arabic, any other in
English.  It reads the script (a structural fact of the text), never a word.
The language rule that closes a user turn is rendered here from
``scr/shared/prompts/style.LANGUAGE_RULE``.
"""
from __future__ import annotations

import re
from typing import Literal

from scr.shared.prompts import render, style as style_prompts

__all__ = [
    "ARABIC_SCRIPT", "Language", "LANGUAGE_NAMES", "image_language_rule", "language_rule", "latin_search_text", "question_language",
    "with_language_rule",
]

Language = Literal["ar", "en"]
#: The Arabic Unicode block; one letter of it makes a message Arabic.
ARABIC_SCRIPT = re.compile(r"[؀-ۿ]")
_LATIN_LETTER = re.compile(r"[A-Za-z]")
#: How the rule names each language to the model.
LANGUAGE_NAMES: dict[str, str] = {"ar": "Arabic", "en": "English"}


def question_language(text: str) -> Language:
    """``ar`` when ``text`` has an Arabic-script letter, else ``en``."""

    return "ar" if isinstance(text, str) and ARABIC_SCRIPT.search(text) else "en"


def language_rule(language: Language) -> str:
    """The rendered language rule for ``language`` (``ar`` or ``en``)."""

    if language not in LANGUAGE_NAMES:
        raise ValueError("language must be ar or en")
    return render(style_prompts.LANGUAGE_RULE, language=LANGUAGE_NAMES[language])


def image_language_rule(language: Language) -> str:
    """The language rule for a message with images (no "no image was sent" sentence)."""

    if language not in LANGUAGE_NAMES:
        raise ValueError("language must be ar or en")
    return render(style_prompts.IMAGE_LANGUAGE_RULE, language=LANGUAGE_NAMES[language])


def with_language_rule(content: str, *, question: str, language: Language | None = None) -> str:
    """A user turn closed by the language rule of ``question`` (or of an explicit ``language``).

    MedMO-8B follows the user turn more than its system prompt (2026-11-05),
    so the rule is the last thing the model reads before it answers.  An
    explicit ``language`` is the English draft of plan 2026-11-08 A8.
    """

    # Harness² round 1 (2026-11-09, L2): the rule as the LAST line was echoed or
    # translated into short answers (3 of 200); as a labelled line just before
    # the question it never was (0 of 200).
    line = LANGUAGE_RULE_HEADER + language_rule(language or question_language(question)) + "\n"
    body = content.rstrip()
    at = body.rfind(question.strip()) if question.strip() else -1
    return body[:at] + line + body[at:] if at >= 0 else line + body


#: The label that introduces the language rule (Harness² L2).
LANGUAGE_RULE_HEADER = "Answer instructions (follow them; never repeat or translate them in the answer): "


def latin_search_text(text: object, *, max_chars: int) -> str | None:
    """``text`` stripped when it is a usable English search query, else ``None`` (plan 2026-11-08 A7).

    Usable: a non-empty string of at most ``max_chars`` characters, written in
    Latin script (a Latin letter and no Arabic-script letter), with no control
    character.  Read from its script only, never from its words.
    """

    if not isinstance(text, str):
        return None
    value = " ".join(text.split())
    if (
        not value or len(value) > max_chars or ARABIC_SCRIPT.search(value)
        or not _LATIN_LETTER.search(value) or any(ord(character) < 32 for character in value)
    ):
        return None
    return value
