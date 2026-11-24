"""Record-only check that each cited sentence is supported by its source (plan 2026-11-08 A6/G8).

The answer is split into sentences with the same splitter as the sentence
coverage count (a ``[S1]`` written after the full stop belongs to the
sentence before it), each cited sentence is paired with each label it cites,
and every pair is scored by the reranker (sentence as the query, the source
text as the document).  A pair whose relevance is under ``min_score`` counts
as low support.  The result is only recorded (decision, trace, metric): it
never changes the answer, its citations or its delivery, and any failure is
``unavailable``.  Pure and stdlib-only; the scorer is passed in.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
import re
from typing import Callable, Literal, Mapping, Sequence

__all__ = [
    "ANSWER_SENTENCE_BOUNDARY",
    "CitationAttributionSettings",
    "attribute_uncited_sentences",
    "CitationPair",
    "CitationSupportRecord",
    "CitationSupportSettings",
    "CitationSupportStatus",
    "TRAILING_CITATION",
    "answer_sentences",
    "citation_pairs",
    "score_citation_pairs",
]

#: A sentence ends at a full stop, question or exclamation mark, or a line break.
ANSWER_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?؟])(?:\s+|$)|\n+")
#: ``[S1]`` written after the terminator; moved before it for segmentation only.
TRAILING_CITATION = re.compile(r"([.!?؟])\s*(\[S[1-9][0-9]*\])")
_LABEL = re.compile(r"\[(S[1-9][0-9]*)\]")
_SPACE_BEFORE_END = re.compile(r"\s+([.!?؟])")

CitationSupportStatus = Literal["off", "scored", "unavailable"]

ENABLED_ENV = "RAVEN_CITATION_SUPPORT_ENABLED"
MIN_SCORE_ENV = "RAVEN_CITATION_SUPPORT_MIN_SCORE"
MAX_SENTENCES_ENV = "RAVEN_CITATION_SUPPORT_MAX_SENTENCES"
TIMEOUT_ENV = "RAVEN_CITATION_SUPPORT_TIMEOUT_SECONDS"


@dataclass(frozen=True, slots=True)
class CitationSupportSettings:
    """``RAVEN_CITATION_SUPPORT_*``: off by default; read once at a composition edge.

    ``min_score`` is a reranker relevance (sigmoid, 0..1), the same scale as
    the retrieval floor ``RAVEN_LIBRARY_MIN_RERANK_RELEVANCE`` (0.1, measured
    2026-11-03: matching excerpts 0.13-0.997, unrelated 0.001-0.063).  The
    reranker is weaker in Arabic, so a per-script calibration comes before any
    use of the result beyond recording it.
    """

    enabled: bool = False
    min_score: float = 0.1
    max_sentences: int = 8
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{ENABLED_ENV} must be true or false")
        score = self.min_score
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= float(score) <= 1:
            raise ValueError(f"{MIN_SCORE_ENV} must be a number from 0 to 1")
        if type(self.max_sentences) is not int or not 1 <= self.max_sentences <= 20:
            raise ValueError(f"{MAX_SENTENCES_ENV} must be an integer from 1 to 20")
        timeout = self.timeout_seconds
        if (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout)) or not 1 <= float(timeout) <= 30
        ):
            raise ValueError(f"{TIMEOUT_ENV} must be from 1 to 30 seconds")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "CitationSupportSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        raw_enabled = (env.get(ENABLED_ENV) or "").strip().lower()
        if raw_enabled not in {"", "true", "false"}:
            raise ValueError(f"{ENABLED_ENV} must be true or false")
        try:
            min_score = float(raw) if (raw := (env.get(MIN_SCORE_ENV) or "").strip()) else defaults.min_score
            max_sentences = int(raw) if (raw := (env.get(MAX_SENTENCES_ENV) or "").strip()) else defaults.max_sentences
            timeout = float(raw) if (raw := (env.get(TIMEOUT_ENV) or "").strip()) else defaults.timeout_seconds
        except ValueError as error:
            raise ValueError(f"{MIN_SCORE_ENV}/{MAX_SENTENCES_ENV}/{TIMEOUT_ENV} must be numbers") from error
        return cls(
            enabled=raw_enabled == "true" if raw_enabled else defaults.enabled,
            min_score=min_score, max_sentences=max_sentences, timeout_seconds=timeout,
        )


@dataclass(frozen=True, slots=True)
class CitationPair:
    """One cited sentence (its text without markers) and one label it cites."""

    sentence: str
    label: str


@dataclass(frozen=True, slots=True)
class CitationSupportRecord:
    """What the check recorded; never a reason to change the answer."""

    status: CitationSupportStatus
    supported_count: int | None = None
    low_support_count: int | None = None

    def __post_init__(self) -> None:
        if self.status not in ("off", "scored", "unavailable"):
            raise ValueError("citation support status is invalid")
        counts = (self.supported_count, self.low_support_count)
        if self.status == "scored":
            if any(type(value) is not int or not 0 <= value <= 20 for value in counts):
                raise ValueError("citation support counts are invalid")
        elif any(value is not None for value in counts):
            raise ValueError("citation support counts need a scored status")

    def decision_fields(self) -> dict[str, object]:
        """The ``NativeAnswerDecision`` fields of this record."""

        return {
            "citation_support_status": self.status,
            "citation_supported_count": self.supported_count,
            "citation_low_support_count": self.low_support_count,
        }

    def metric_fields(self) -> dict[str, object]:
        """The allowlisted metric fields (``scr/observability.py``)."""

        return {
            key: value for key, value in (
                ("citation_support_status", self.status),
                ("citation_supported_count", self.supported_count),
                ("citation_low_support_count", self.low_support_count),
            ) if value is not None
        }


def answer_sentences(answer: str | None) -> list[str]:
    """The answer's sentences, each keeping the ``[S#]`` written right after its terminator."""

    if not isinstance(answer, str) or not answer.strip():
        return []
    segmented = TRAILING_CITATION.sub(r"\2\1", answer)
    return [item.strip() for item in ANSWER_SENTENCE_BOUNDARY.split(segmented) if item.strip()]


def citation_pairs(answer: str | None, valid_labels: Sequence[str], *, max_sentences: int) -> tuple[CitationPair, ...]:
    """(sentence, label) for the first ``max_sentences`` sentences that cite a valid label."""

    labels = {label for label in valid_labels if isinstance(label, str) and re.fullmatch(r"S[1-9][0-9]*", label)}
    pairs: list[CitationPair] = []
    cited = 0
    for sentence in answer_sentences(answer):
        cited_labels = [label for label in dict.fromkeys(_LABEL.findall(sentence)) if label in labels]
        if not cited_labels:
            continue
        cited += 1
        if cited > max_sentences:
            break
        text = _SPACE_BEFORE_END.sub(r"\1", _LABEL.sub("", sentence)).strip()
        if text:
            pairs.extend(CitationPair(sentence=text, label=label) for label in cited_labels)
    return tuple(pairs[:20])


def score_citation_pairs(
    pairs: Sequence[CitationPair],
    source_texts: Mapping[str, str],
    *,
    score: Callable[[str, list[str]], list[float]],
    relevance: Callable[[float], float],
    min_score: float,
) -> CitationSupportRecord:
    """Score every pair; ``unavailable`` when any score is missing or invalid.

    ``score`` is the reranker port (``LibraryRerankerPort.score``) and
    ``relevance`` maps its raw score to the 0..1 relevance the floor uses.
    """

    if not pairs:
        return CitationSupportRecord(status="off")
    supported = low = 0
    for pair in pairs:
        text = source_texts.get(pair.label)
        if not isinstance(text, str) or not text.strip():
            return CitationSupportRecord(status="unavailable")
        scores = score(pair.sentence, [text])
        if not isinstance(scores, (list, tuple)) or len(scores) != 1:
            return CitationSupportRecord(status="unavailable")
        value = relevance(scores[0])
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return CitationSupportRecord(status="unavailable")
        if float(value) >= min_score:
            supported += 1
        else:
            low += 1
    return CitationSupportRecord(status="scored", supported_count=min(supported, 20), low_support_count=min(low, 20))


# --- plan 2026-11-19 (4.5): give an uncited sentence the source that supports it ---

ATTRIBUTION_ENABLED_ENV = "RAVEN_CITATION_ATTRIBUTION_ENABLED"
ATTRIBUTION_MIN_SCORE_ENV = "RAVEN_CITATION_ATTRIBUTION_MIN_SCORE"
ATTRIBUTION_MAX_SENTENCES_ENV = "RAVEN_CITATION_ATTRIBUTION_MAX_SENTENCES"
ATTRIBUTION_TIMEOUT_ENV = "RAVEN_CITATION_ATTRIBUTION_TIMEOUT_SECONDS"
#: A sentence shorter than this many words is a heading or a connective, never attributed.
ATTRIBUTION_MIN_WORDS = 4
_ATTRIBUTION_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True, slots=True)
class CitationAttributionSettings:
    """``RAVEN_CITATION_ATTRIBUTION_*``: off until measured (plan 2026-11-19, 4.5).

    ``min_score`` is the reranker relevance (0..1) a source must reach for a
    sentence the model left uncited; it is calibrated per language on the
    labelled Harness cases before the default is switched on.  Each checked
    sentence costs one reranker call against every prompt source, so
    ``max_sentences`` bounds the extra GPU work of one answer.
    """

    enabled: bool = False
    min_score: float = 0.5
    max_sentences: int = 6
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{ATTRIBUTION_ENABLED_ENV} must be true or false")
        score = self.min_score
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 < float(score) <= 1:
            raise ValueError(f"{ATTRIBUTION_MIN_SCORE_ENV} must be a number above 0 and at most 1")
        if type(self.max_sentences) is not int or not 1 <= self.max_sentences <= 20:
            raise ValueError(f"{ATTRIBUTION_MAX_SENTENCES_ENV} must be an integer from 1 to 20")
        timeout = self.timeout_seconds
        if (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout)) or not 1 <= float(timeout) <= 30
        ):
            raise ValueError(f"{ATTRIBUTION_TIMEOUT_ENV} must be from 1 to 30 seconds")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "CitationAttributionSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        raw_enabled = (env.get(ATTRIBUTION_ENABLED_ENV) or "").strip().lower()
        if raw_enabled not in {"", "true", "false"}:
            raise ValueError(f"{ATTRIBUTION_ENABLED_ENV} must be true or false")
        try:
            min_score = float(raw) if (raw := (env.get(ATTRIBUTION_MIN_SCORE_ENV) or "").strip()) else defaults.min_score
            max_sentences = (
                int(raw) if (raw := (env.get(ATTRIBUTION_MAX_SENTENCES_ENV) or "").strip()) else defaults.max_sentences
            )
            timeout = float(raw) if (raw := (env.get(ATTRIBUTION_TIMEOUT_ENV) or "").strip()) else defaults.timeout_seconds
        except ValueError as error:
            raise ValueError(
                f"{ATTRIBUTION_MIN_SCORE_ENV}/{ATTRIBUTION_MAX_SENTENCES_ENV}/{ATTRIBUTION_TIMEOUT_ENV} must be numbers"
            ) from error
        return cls(
            enabled=raw_enabled == "true" if raw_enabled else defaults.enabled,
            min_score=min_score, max_sentences=max_sentences, timeout_seconds=timeout,
        )


def attribute_uncited_sentences(
    answer: str,
    source_texts: Mapping[str, str],
    *,
    score: Callable[[str, list[str]], list[float]],
    relevance: Callable[[float], float],
    min_score: float,
    max_sentences: int,
) -> tuple[str, int]:
    """``answer`` with a ``[S#]`` added to each uncited sentence a source supports, and how many.

    A sentence counts as cited when it carries a label or one follows its
    terminator.  For the first ``max_sentences`` uncited sentences (of at
    least ``ATTRIBUTION_MIN_WORDS`` words, not ending in ":"), the reranker
    scores the sentence against every source in one call; the best source is
    added only when its relevance reaches ``min_score``.  The label goes
    before the sentence's own terminator.  Text is otherwise unchanged.
    """

    labels = [label for label, text in source_texts.items() if isinstance(text, str) and text.strip()]
    if not isinstance(answer, str) or not answer.strip() or not labels:
        return answer, 0
    texts = [source_texts[label] for label in labels]
    pieces: list[str] = []
    cursor = checked = added = 0
    boundaries = list(ANSWER_SENTENCE_BOUNDARY.finditer(answer)) + [None]
    for boundary in boundaries:
        end = boundary.start() if boundary is not None else len(answer)
        segment = answer[cursor:end]
        following = answer[end:end + 12] if boundary is not None else ""
        # Labels written after the previous sentence's terminator belong to it.
        lead = re.match(r"(?:\s*\[S[1-9][0-9]*\])+\s*", segment)
        prefix = lead.group(0) if lead else ""
        segment = segment[len(prefix):]
        body = segment.rstrip()
        cited = bool(_LABEL.search(segment)) or bool(re.match(r"\s*\[S[1-9]", following))
        words = _ATTRIBUTION_WORD.findall(body)
        if (
            not cited and checked < max_sentences and len(words) >= ATTRIBUTION_MIN_WORDS
            and not body.endswith(":")
        ):
            checked += 1
            plain = _SPACE_BEFORE_END.sub(r"\1", body).strip()
            scores = score(plain, list(texts))
            if isinstance(scores, (list, tuple)) and len(scores) == len(texts):
                values = [relevance(value) for value in scores]
                best = max(range(len(values)), key=lambda index: values[index])
                if isinstance(values[best], (int, float)) and math.isfinite(float(values[best])) \
                        and float(values[best]) >= min_score:
                    terminal = body[-1] if body and body[-1] in ".!?؟" else ""
                    stem = body[:-1].rstrip() if terminal else body
                    segment = stem + f" [{labels[best]}]" + terminal + segment[len(body):]
                    added += 1
        pieces.append(prefix + segment)
        if boundary is not None:
            pieces.append(answer[boundary.start():boundary.end()])
            cursor = boundary.end()
    return "".join(pieces), added
