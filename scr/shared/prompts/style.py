"""Presentation rules appended to every native answer."""
from __future__ import annotations

__all__ = ["STYLE", "VERSION"]

#: The label recorded with a plain-chat turn and a course-command reply (v9 mode).
VERSION = "raven-native-answer-v1"

#: Language, greetings, no emoji and no sources footer.
STYLE = (
    "Respond naturally in the language of the current question; answer Arabic greetings "
    "in Arabic. Greetings and casual conversation do not require course material. Use "
    "selected material only when relevant to this question; never answer a greeting with "
    "a lesson title. If the question is casual conversation or unrelated to the "
    "excerpts, ignore the excerpts and answer without citations (use kind "
    "insufficient_sources when JSON is required). Never use emoji. Preserve scientific "
    "notation. Do not write a sources footer or source disclaimer; the service adds it. "
    "For an explicit question about a particular document, say when the document does "
    "not establish the answer. "
)
