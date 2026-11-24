"""Deterministic answer-quality helpers shared by every channel (plan W1/W3, 2026-11-05).

Seen on production (Raven and mobile share the dispatcher):

* a greedy 8B model fell into a loop ("الجسم النقطي: ..." twenty times) until
  the token limit, and the looping answer, fed back as history, was copied by
  the next answer;
* the presentation marks of ``scr.shared.bidi`` (RLM, LRI/PDI) and the
  service's sources line came back through Raven's plain ``content`` and
  reached the next prompt.

These helpers are pure (stdlib only); ``AnswerQualitySettings`` is read once
at a composition edge and its limits are passed in.  They never rewrite an answer's meaning; they only
remove presentation marks and cut a detected loop at the last sentence before
it repeats.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from scr.shared.prompts.answer import FORMAT_EXAMPLES

__all__ = [
    "AnswerQualitySettings",
    "DEFAULT_LOOP_MIN_REPEATS",
    "DEFAULT_LOOP_NGRAM_WORDS",
    "LOOP_MIN_REPEATS_ENV",
    "LOOP_NGRAM_WORDS_ENV",
    "LoopCheck",
    "DegenerateReason",
    "check_loop",
    "condense_to_words",
    "degenerate_answer",
    "degenerate_history_answer",
    "incomplete_answer",
    "new_word_count",
    "repetition_rate",
    "remove_presentation_marks",
    "truncate_loop",
]

#: A word n-gram of this many words, seen this many times, is a loop.
DEFAULT_LOOP_NGRAM_WORDS = 8
DEFAULT_LOOP_MIN_REPEATS = 3

#: Every invisible direction or joiner mark a stored, shown or copied answer
#: can carry: LRM/RLM, the embeddings/overrides, the isolates, zero-width
#: space/joiners, word joiner and BOM.
_PRESENTATION_MARKS = re.compile("[​-‏‪-‮⁠⁦-⁩﻿]")
#: Combining marks inside a word: Arabic tashkeel and Quranic marks, and Latin
#: combining diacritics.  ``\w`` excludes them (Unicode Mn), so "يُعرف" was
#: split into "ي" and "عرف" (2026-11-08); they belong to the word and are
#: dropped from its comparison key.
_COMBINING_MARKS = "\u0300-\u036f\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed"
_WORD = re.compile(rf"(?:[^\W_]|[{_COMBINING_MARKS}])+", re.UNICODE)
_MARK_CHARS = re.compile(rf"[{_COMBINING_MARKS}]")
#: Sentence ends: Latin and Arabic punctuation, a line break, or the start of
#: a numbered item ("2." / "٢." / "2-").
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?؟؛])(?<![0-9٠-٩][.])\s+|\n+|\s+(?=(?:[0-9٠-٩]{1,3}[.)\-]\s))")
_ITEM_NUMBER = re.compile(r"^\s*(?:[0-9٠-٩]{1,3}[.)\-]|[-*•])\s*")


LOOP_NGRAM_WORDS_ENV = "RAVEN_ANSWER_LOOP_NGRAM_WORDS"
LOOP_MIN_REPEATS_ENV = "RAVEN_ANSWER_LOOP_MIN_REPEATS"
HISTORY_ASSISTANT_MAX_WORDS_ENV = "RAVEN_HISTORY_ASSISTANT_MAX_WORDS"
HISTORY_MAX_REPETITION_RATE_ENV = "RAVEN_HISTORY_MAX_REPETITION_RATE"
HISTORY_REPETITION_NGRAM_ENV = "RAVEN_HISTORY_REPETITION_NGRAM_WORDS"
HISTORY_ECHO_MIN_NEW_WORDS_ENV = "RAVEN_HISTORY_ECHO_MIN_NEW_WORDS"
#: An earlier answer whose share of repeated word n-grams (seq-rep-n, Welleck
#: et al. 2020; human text ~0.006) exceeds this never re-enters a prompt.
#: Measured 2026-11-08 on 96 production answers plus three sound parallel
#: lists ("Superior rectus: moves the eye up", ...), judged as generated:
#: seq-rep-4 is the only size that separates them -- every degenerate answer
#: >= 0.122 (the screenshot loop), every sound one <= 0.098 (n=3 flagged the
#: muscle list at 0.208).  The limit sits midway; each drop is logged with its
#: reason so it can be recalibrated.  A repeated answer in context makes the
#: model repeat it (self-reinforcement, Xu et al. 2022); 1.0 turns it off.
DEFAULT_HISTORY_MAX_REPETITION_RATE = 0.11
DEFAULT_HISTORY_REPETITION_NGRAM_WORDS = 4
#: An earlier answer that adds fewer words than this beyond its question (an
#: echo: "يعني ايه؟" answered "يعني ايه؟") never re-enters a prompt; 0 is off.
DEFAULT_HISTORY_ECHO_MIN_NEW_WORDS = 1
ANSWER_MAX_REPETITION_RATE_ENV = "RAVEN_ANSWER_MAX_REPETITION_RATE"
ANSWER_REGENERATION_ENABLED_ENV = "RAVEN_ANSWER_REGENERATION_ENABLED"
ANSWER_REGENERATION_TIMEOUT_ENV = "RAVEN_ANSWER_REGENERATION_TIMEOUT_SECONDS"
#: A new answer above this seq-rep-4 (the same measurement as the history
#: limit) is degenerate and regenerated once (plan 2026-11-08, phase 3).
DEFAULT_ANSWER_MAX_REPETITION_RATE = 0.11
#: The second attempt starts only if this much of the job's window remains.
DEFAULT_ANSWER_REGENERATION_TIMEOUT_SECONDS = 120.0
ANSWER_MIN_COMPLETE_TOKENS_ENV = "RAVEN_ANSWER_MIN_COMPLETE_TOKENS"
#: A new answer the model itself ended (``finish_reason=stop``) in fewer output
#: tokens than this is ``incomplete`` (plan 2026-11-08 A3/G2).  Measured on
#: production 2026-11-08: the answers that stopped after their opening line
#: ("...are:") had 8, 11, 14 and 19 tokens; the shortest sound answers 20-21
#: (``design/review/eval/VALIDATION-20261108.ar.md`` §2).  0 is off.
DEFAULT_ANSWER_MIN_COMPLETE_TOKENS = 20
ANSWER_MAX_FOREIGN_LETTERS_ENV = "RAVEN_ANSWER_MAX_FOREIGN_LETTERS"
#: Plan phase 7 / F1 (2026-11-10): the newest earlier answer enters the prompt
#: with more of its words than the older ones, so a follow-up keeps its context.
HISTORY_LAST_ANSWER_MAX_WORDS_ENV = "RAVEN_HISTORY_LAST_ANSWER_MAX_WORDS"
#: Plan 2026-11-11 wave 4.2 (default off until Harness² measures them).
ANSWER_TRIM_TRAILING_ECHO_ENV = "RAVEN_ANSWER_TRIM_TRAILING_ECHO"
ANSWER_MERGE_CITATION_RUNS_ENV = "RAVEN_ANSWER_MERGE_CITATION_RUNS"
#: Plan 2026-11-19 (4.6): each citation names the page its sentence came from.
CITATION_EXACT_PAGE_ENABLED_ENV = "RAVEN_CITATION_EXACT_PAGE_ENABLED"
ANSWER_TEMPLATE_ECHO_ENV = "RAVEN_ANSWER_TEMPLATE_ECHO_ENABLED"
DEFAULT_HISTORY_LAST_ANSWER_MAX_WORDS = 300
DEFAULT_ANSWER_MAX_FOREIGN_LETTERS = 0
MAX_ANSWER_MIN_COMPLETE_TOKENS = 256
#: How much of an earlier assistant answer the next prompt sees (2026-11-05):
#: a small model copies long context verbatim, so a prior answer is kept to
#: its first sentences.  0 keeps answers whole.
DEFAULT_HISTORY_ASSISTANT_MAX_WORDS = 80


@dataclass(frozen=True, slots=True)
class AnswerQualitySettings:
    """The loop limits (``RAVEN_ANSWER_LOOP_*``); read once at a composition edge."""

    loop_ngram_words: int = DEFAULT_LOOP_NGRAM_WORDS
    loop_min_repeats: int = DEFAULT_LOOP_MIN_REPEATS
    history_assistant_max_words: int = DEFAULT_HISTORY_ASSISTANT_MAX_WORDS
    history_max_repetition_rate: float = DEFAULT_HISTORY_MAX_REPETITION_RATE
    history_repetition_ngram_words: int = DEFAULT_HISTORY_REPETITION_NGRAM_WORDS
    history_echo_min_new_words: int = DEFAULT_HISTORY_ECHO_MIN_NEW_WORDS
    answer_max_repetition_rate: float = DEFAULT_ANSWER_MAX_REPETITION_RATE
    regeneration_enabled: bool = True
    regeneration_timeout_seconds: float = DEFAULT_ANSWER_REGENERATION_TIMEOUT_SECONDS
    answer_min_complete_tokens: int = DEFAULT_ANSWER_MIN_COMPLETE_TOKENS
    #: Letters of a third script an answer may hold before one regeneration
    #: (``RAVEN_ANSWER_MAX_FOREIGN_LETTERS``, Harness² L10); -1 turns it off.
    answer_max_foreign_letters: int = DEFAULT_ANSWER_MAX_FOREIGN_LETTERS
    #: Words of the newest earlier answer kept in the prompt (phase 7); 0 means
    #: the same limit as the older answers (``history_assistant_max_words``).
    history_last_answer_max_words: int = DEFAULT_HISTORY_LAST_ANSWER_MAX_WORDS
    #: Wave 4.2a: cut a closing paragraph that only repeats the question.
    trim_trailing_echo: bool = False
    #: Wave 4.2b: a run of adjacent markers keeps each label once ("[S1][S1]" -> "[S1]").
    merge_citation_runs: bool = False
    #: Plan 2026-11-19 (4.6): the sources block names the cited page of each
    #: sentence (``retrieval_context.cited_page_for``), not the excerpt's range.
    citation_exact_page: bool = True
    #: 2026-11-19 judge round: an answer that copied the prompt's own format example
    #: ("X is defined as Y") is degenerate (``template_echo``) and regenerated once.
    #: Read against our prompt constant, never the student's words.
    template_echo_check: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.template_echo_check, bool):
            raise ValueError(f"{ANSWER_TEMPLATE_ECHO_ENV} must be true or false")
        if not isinstance(self.citation_exact_page, bool):
            raise ValueError(f"{CITATION_EXACT_PAGE_ENABLED_ENV} must be true or false")
        if type(self.history_last_answer_max_words) is not int or not 0 <= self.history_last_answer_max_words <= 2000:
            raise ValueError(f"{HISTORY_LAST_ANSWER_MAX_WORDS_ENV} must be an integer from 0 through 2000")
        if type(self.answer_max_foreign_letters) is not int or not -1 <= self.answer_max_foreign_letters <= 100:
            raise ValueError(f"{ANSWER_MAX_FOREIGN_LETTERS_ENV} must be an integer from -1 (off) through 100")
        if (
            type(self.answer_min_complete_tokens) is not int
            or not 0 <= self.answer_min_complete_tokens <= MAX_ANSWER_MIN_COMPLETE_TOKENS
        ):
            raise ValueError(
                f"{ANSWER_MIN_COMPLETE_TOKENS_ENV} must be an integer from 0 through {MAX_ANSWER_MIN_COMPLETE_TOKENS}"
            )
        answer_rate = self.answer_max_repetition_rate
        if isinstance(answer_rate, bool) or not isinstance(answer_rate, (int, float)) or not 0 < float(answer_rate) <= 1:
            raise ValueError(f"{ANSWER_MAX_REPETITION_RATE_ENV} must be a number above 0 and at most 1")
        if not isinstance(self.regeneration_enabled, bool):
            raise ValueError(f"{ANSWER_REGENERATION_ENABLED_ENV} must be true or false")
        timeout = self.regeneration_timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 5 <= float(timeout) <= 420:
            raise ValueError(f"{ANSWER_REGENERATION_TIMEOUT_ENV} must be from 5 to 420 seconds")
        rate = self.history_max_repetition_rate
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 < float(rate) <= 1:
            raise ValueError(f"{HISTORY_MAX_REPETITION_RATE_ENV} must be a number above 0 and at most 1")
        if type(self.history_repetition_ngram_words) is not int or not 2 <= self.history_repetition_ngram_words <= 10:
            raise ValueError(f"{HISTORY_REPETITION_NGRAM_ENV} must be an integer from 2 through 10")
        if type(self.history_echo_min_new_words) is not int or not 0 <= self.history_echo_min_new_words <= 20:
            raise ValueError(f"{HISTORY_ECHO_MIN_NEW_WORDS_ENV} must be an integer from 0 through 20")
        if type(self.history_assistant_max_words) is not int or not 0 <= self.history_assistant_max_words <= 2000:
            raise ValueError(f"{HISTORY_ASSISTANT_MAX_WORDS_ENV} must be an integer from 0 through 2000")
        if type(self.loop_ngram_words) is not int or not 2 <= self.loop_ngram_words <= 50:
            raise ValueError(f"{LOOP_NGRAM_WORDS_ENV} must be an integer from 2 through 50")
        if type(self.loop_min_repeats) is not int or not 2 <= self.loop_min_repeats <= 20:
            raise ValueError(f"{LOOP_MIN_REPEATS_ENV} must be an integer from 2 through 20")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "AnswerQualitySettings":
        env = os.environ if environ is None else environ

        def number(name: str, default: int) -> int:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None

        def flag(name: str, default: bool) -> bool:
            raw = (env.get(name) or "").strip().lower()
            if not raw:
                return default
            if raw not in {"true", "false"}:
                raise ValueError(f"{name} must be true or false")
            return raw == "true"

        def decimal(name: str, default: float) -> float:
            raw = (env.get(name) or "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise ValueError(f"{name} must be a number") from None

        return cls(
            loop_ngram_words=number(LOOP_NGRAM_WORDS_ENV, DEFAULT_LOOP_NGRAM_WORDS),
            loop_min_repeats=number(LOOP_MIN_REPEATS_ENV, DEFAULT_LOOP_MIN_REPEATS),
            history_assistant_max_words=number(HISTORY_ASSISTANT_MAX_WORDS_ENV, DEFAULT_HISTORY_ASSISTANT_MAX_WORDS),
            history_max_repetition_rate=decimal(HISTORY_MAX_REPETITION_RATE_ENV, DEFAULT_HISTORY_MAX_REPETITION_RATE),
            history_repetition_ngram_words=number(HISTORY_REPETITION_NGRAM_ENV, DEFAULT_HISTORY_REPETITION_NGRAM_WORDS),
            history_echo_min_new_words=number(HISTORY_ECHO_MIN_NEW_WORDS_ENV, DEFAULT_HISTORY_ECHO_MIN_NEW_WORDS),
            answer_max_repetition_rate=decimal(ANSWER_MAX_REPETITION_RATE_ENV, DEFAULT_ANSWER_MAX_REPETITION_RATE),
            regeneration_enabled=flag(ANSWER_REGENERATION_ENABLED_ENV, True),
            regeneration_timeout_seconds=decimal(ANSWER_REGENERATION_TIMEOUT_ENV, DEFAULT_ANSWER_REGENERATION_TIMEOUT_SECONDS),
            answer_min_complete_tokens=number(ANSWER_MIN_COMPLETE_TOKENS_ENV, DEFAULT_ANSWER_MIN_COMPLETE_TOKENS),
            answer_max_foreign_letters=number(ANSWER_MAX_FOREIGN_LETTERS_ENV, DEFAULT_ANSWER_MAX_FOREIGN_LETTERS),
            history_last_answer_max_words=number(
                HISTORY_LAST_ANSWER_MAX_WORDS_ENV, DEFAULT_HISTORY_LAST_ANSWER_MAX_WORDS,
            ),
            trim_trailing_echo=flag(ANSWER_TRIM_TRAILING_ECHO_ENV, False),
            merge_citation_runs=flag(ANSWER_MERGE_CITATION_RUNS_ENV, False),
            citation_exact_page=flag(CITATION_EXACT_PAGE_ENABLED_ENV, True),
            template_echo_check=flag(ANSWER_TEMPLATE_ECHO_ENV, True),
        )


def remove_presentation_marks(text: str) -> str:
    """``text`` without invisible direction and joiner marks."""

    return _PRESENTATION_MARKS.sub("", text)


def _word_key(token: str) -> str:
    """A word as it is compared: lower case, without combining marks."""

    return _MARK_CHARS.sub("", token.lower())


def _words(text: str) -> list[str]:
    return [key for key in (_word_key(token) for token in _WORD.findall(text)) if key]


@dataclass(frozen=True, slots=True)
class LoopCheck:
    """The most repeated word n-gram and how many times it occurs."""

    repeats: int
    looping: bool


def check_loop(
    text: str, *, ngram_words: int = DEFAULT_LOOP_NGRAM_WORDS, min_repeats: int = DEFAULT_LOOP_MIN_REPEATS
) -> LoopCheck:
    """Whether ``text`` repeats one ``ngram_words``-word sequence ``min_repeats`` times or more."""

    if ngram_words < 2 or min_repeats < 2:
        raise ValueError("loop limits are invalid")
    words = _words(text)
    if len(words) < ngram_words:
        return LoopCheck(0, False)
    counts = Counter(tuple(words[index:index + ngram_words]) for index in range(len(words) - ngram_words + 1))
    repeats = max(counts.values())
    return LoopCheck(repeats, repeats >= min_repeats)


def _sentence_key(sentence: str) -> str:
    return " ".join(_words(_ITEM_NUMBER.sub("", sentence)))


def truncate_loop(
    text: str, *, ngram_words: int = DEFAULT_LOOP_NGRAM_WORDS, min_repeats: int = DEFAULT_LOOP_MIN_REPEATS
) -> tuple[str, bool]:
    """``text`` cut before its first repeated sentence when it loops; ``(text, False)`` otherwise.

    A loop is a repeated word n-gram (``check_loop``).  The cut keeps every
    sentence up to the first one whose words already appeared as an earlier
    sentence, so "1. A. 2. B. 3. B. 4. B." keeps "1. A. 2. B.".  When no whole
    sentence repeats (a loop inside one long sentence), the text is cut where
    the repeated n-gram first occurs a second time.
    """

    if not check_loop(text, ngram_words=ngram_words, min_repeats=min_repeats).looping:
        return text, False
    # Sentence spans over the original text, so the cut keeps its line
    # breaks and list layout.
    starts = [0, *(match.end() for match in _SENTENCE_SPLIT.finditer(text))]
    ends = [match.start() for match in _SENTENCE_SPLIT.finditer(text)] + [len(text)]
    seen: set[str] = set()
    for start, end in zip(starts, ends):
        key = _sentence_key(text[start:end])
        if not key:
            continue
        if key in seen:
            return text[:start].rstrip(), True
        seen.add(key)
    words = list(_WORD.finditer(text))
    keys = [_word_key(match.group(0)) for match in words]
    first_seen: dict[tuple[str, ...], int] = {}
    for index in range(len(keys) - ngram_words + 1):
        gram = tuple(keys[index:index + ngram_words])
        if gram in first_seen:
            return text[: words[index].start()].rstrip(" ,،;؛"), True
        first_seen[gram] = index
    return text, False


def condense_to_words(text: str, *, max_words: int) -> str:
    """``text`` cut to whole sentences within ``max_words`` words (0: unchanged).

    A sentence is never cut in the middle; when even the first sentence is
    longer, its first ``max_words`` words are kept.  An ellipsis marks a cut,
    so the model reads it as a shortened earlier answer, not a complete one.
    """

    if max_words <= 0 or len(_WORD.findall(text)) <= max_words:
        return text
    kept_end = 0
    starts = [0, *(match.end() for match in _SENTENCE_SPLIT.finditer(text))]
    ends = [match.start() for match in _SENTENCE_SPLIT.finditer(text)] + [len(text)]
    for start, end in zip(starts, ends):
        if len(_WORD.findall(text[:end])) > max_words:
            break
        kept_end = end
    if kept_end == 0:
        words = list(_WORD.finditer(text))
        kept_end = words[max_words - 1].end()
    return text[:kept_end].rstrip() + " …"


def repetition_rate(text: str, *, ngram_words: int) -> float:
    """seq-rep-n (Welleck et al. 2020): the share of the text's word n-grams that repeat an earlier one."""

    if ngram_words < 1:
        raise ValueError("repetition n-gram size is invalid")
    words = _words(text)
    grams = [tuple(words[index:index + ngram_words]) for index in range(len(words) - ngram_words + 1)]
    return 0.0 if not grams else 1 - len(set(grams)) / len(grams)


def new_word_count(answer: str, question: str) -> int:
    """How many distinct words of ``answer`` its question did not already contain."""

    return len(set(_words(answer)) - set(_words(question)))


DegenerateReason = Literal["empty", "repetitive", "echo", "incomplete", "foreign_script", "template_echo"]

_LABELS = re.compile(r"\[S\d{1,3}\]|\{\{\d{1,3}\}\}")


def _without_marks(text: str) -> str:
    """``text`` without combining marks (Arabic diacritics), so "يُعرَّف" reads as "يعرف"."""
    return "".join(char for char in unicodedata.normalize("NFD", text) if not unicodedata.category(char).startswith("M"))


def _template_core(example: str) -> str:
    """``"X is defined as Y [S1]."`` -> ``"x is defined as y"``: the part a copied answer keeps."""
    return " ".join(_LABELS.sub(" ", _without_marks(example)).strip().rstrip(".").lower().split())


def copies_format_example(answer: str, examples: tuple[str, ...]) -> bool:
    """The answer holds one of the prompt's own format examples, placeholders and all."""
    text = " ".join(_LABELS.sub(" ", _without_marks(answer or "")).lower().split())
    return any(core and core in text for core in (_template_core(example) for example in examples))

#: Harness² L10 (2026-11-09): Arabic answers held words of a third script
#: ("полупроводниковая", "苍蝇", "вековых"; 4 of 200).  A letter is foreign when
#: its Unicode name is of no script the students read -- Latin and Arabic, and
#: Greek for the medical symbols (alpha, beta, mu) -- nor a symbol letter of the
#: Latin-1 or Letterlike blocks (micro sign, ohm).  Read from Unicode only.
_ANSWER_SCRIPTS = ("LATIN", "ARABIC", "GREEK", "FULLWIDTH LATIN", "MODIFIER LETTER")
_SYMBOL_LETTER_BLOCKS = ((0x0000, 0x024F), (0x2100, 0x214F))


def foreign_script_letters(text: str) -> int:
    """How many letters of ``text`` are of a script outside ``_ANSWER_SCRIPTS`` (Unicode names only)."""

    count = 0
    for char in text:
        if not unicodedata.category(char).startswith("L"):
            continue
        point = ord(char)
        if any(low <= point <= high for low, high in _SYMBOL_LETTER_BLOCKS):
            continue
        if not unicodedata.name(char, "").startswith(_ANSWER_SCRIPTS):
            count += 1
    return count


def _degenerate(
    text: str, *, question: str | None, max_repetition_rate: float, ngram_words: int, min_new_words: int,
) -> "DegenerateReason | None":
    if not _words(text):
        return "empty"
    if max_repetition_rate < 1 and repetition_rate(text, ngram_words=ngram_words) > max_repetition_rate:
        return "repetitive"
    if question is not None and min_new_words > 0 and new_word_count(text, question) < min_new_words:
        return "echo"
    return None


def incomplete_answer(
    finish_reason: str | None, output_tokens: int | None, settings: AnswerQualitySettings
) -> "DegenerateReason | None":
    """``incomplete`` when the model itself stopped a new answer under the measured floor.

    Plan 2026-11-08 A3 (G2): a structural fact of the call, never the text --
    ``finish_reason == "stop"`` with a known ``output_tokens`` below
    ``answer_min_complete_tokens``.  A ``length`` cut, an unknown count or a
    floor of 0 is never incomplete.
    """

    floor = settings.answer_min_complete_tokens
    if (
        floor <= 0 or finish_reason != "stop"
        or type(output_tokens) is not int or output_tokens < 0
    ):
        return None
    return "incomplete" if output_tokens < floor else None


def degenerate_answer(
    answer: str, *, question: str | None, settings: AnswerQualitySettings,
    finish_reason: str | None = None, output_tokens: int | None = None,
) -> "DegenerateReason | None":
    """Why a new answer, as generated, is degenerate and worth one regeneration, or ``None``.

    The text measures come first (empty, repetitive, echo); then, from the
    call's own facts, an answer the model stopped too early (``incomplete``);
    then letters of a third script (``foreign_script``, Harness² L10).
    """

    return _degenerate(
        answer, question=question, max_repetition_rate=settings.answer_max_repetition_rate,
        ngram_words=settings.history_repetition_ngram_words, min_new_words=settings.history_echo_min_new_words,
    ) or incomplete_answer(finish_reason, output_tokens, settings) or (
        "foreign_script"
        if settings.answer_max_foreign_letters >= 0 and foreign_script_letters(answer) > settings.answer_max_foreign_letters
        else None
    ) or (
        "template_echo"
        if settings.template_echo_check and copies_format_example(answer, FORMAT_EXAMPLES)
        else None
    )


def degenerate_history_answer(
    answer: str, *, question: str | None, settings: AnswerQualitySettings
) -> DegenerateReason | None:
    """Why an earlier (already cleaned) answer must stay out of the next prompt, or ``None``.

    Structural measures only, never words: no content, a repetition rate above
    the measured limit, or nothing added beyond the question it answered.
    """

    return _degenerate(
        answer, question=question, max_repetition_rate=settings.history_max_repetition_rate,
        ngram_words=settings.history_repetition_ngram_words, min_new_words=settings.history_echo_min_new_words,
    )


_CITATION_RUN = re.compile(r"(?:\[S\d{1,3}\][ \t]*){2,}")
_CITATION = re.compile(r"\[S\d{1,3}\]")


def merge_citation_runs(text: str) -> tuple[str, int]:
    """Keep each label once in a run of adjacent citation markers (wave 4.2b).

    ``[S1][S2][S1][S2][S1]`` becomes ``[S1][S2]``: the same sources in their
    first order, so no claim loses or gains a source.  Returns the text and how
    many markers were removed.  Words are never touched.
    """

    removed = 0

    def collapse(match: re.Match[str]) -> str:
        nonlocal removed
        labels = _CITATION.findall(match.group(0))
        kept = list(dict.fromkeys(labels))
        removed += len(labels) - len(kept)
        trailing = match.group(0)[len(match.group(0).rstrip(" \t")):]
        return "".join(kept) + trailing

    return _CITATION_RUN.sub(collapse, text), removed


def trim_trailing_echo(answer: str, question: str) -> tuple[str, bool]:
    """Cut a final paragraph that only restates the question (wave 4.2a).

    The closing paragraph is an echo when it adds no word the question lacks
    (``new_word_count == 0``) and the answer keeps content before it.  The
    model's own words decide nothing here: the comparison is word sets, the
    measure the history filter already uses.
    """

    text = answer.rstrip()
    cut = text.rfind("\n")
    if cut <= 0 or not question.strip():
        return answer, False
    head, tail = text[:cut].rstrip(), text[cut + 1:].strip()
    if not tail or not head or not _words(tail):
        return answer, False
    if new_word_count(tail, question) == 0:
        return head, True
    return answer, False
