"""The record-only citation-support check (plan 2026-11-08 A6/G8)."""

from __future__ import annotations

import pytest

from scr.shared.citation_support import (
    CitationPair, CitationSupportRecord, CitationSupportSettings, answer_sentences, citation_pairs,
    score_citation_pairs,
)


def test_a_trailing_marker_belongs_to_the_sentence_before_it():
    assert answer_sentences("The retina senses light. [S1] The lens focuses it.[S2]") == [
        "The retina senses light[S1].", "The lens focuses it[S2].",
    ]
    assert answer_sentences("") == [] and answer_sentences(None) == []


def test_pairs_name_only_valid_labels_and_are_bounded():
    answer = "A is B [S1][S2]. C is D [S9]. E is F [S2].\nG."
    pairs = citation_pairs(answer, ("S1", "S2"), max_sentences=8)
    assert pairs == (
        CitationPair("A is B.", "S1"), CitationPair("A is B.", "S2"), CitationPair("E is F.", "S2"),
    )
    assert citation_pairs(answer, ("S1", "S2"), max_sentences=1) == pairs[:2]


def test_scores_are_counted_against_the_floor():
    pairs = (CitationPair("A is B.", "S1"), CitationPair("C is D.", "S2"))
    scores = {"A is B.": 0.9, "C is D.": 0.01}
    record = score_citation_pairs(
        pairs, {"S1": "source one", "S2": "source two"},
        score=lambda query, documents: [scores[query]], relevance=lambda value: value, min_score=0.1,
    )
    assert record == CitationSupportRecord(status="scored", supported_count=1, low_support_count=1)
    assert record.decision_fields() == {
        "citation_support_status": "scored", "citation_supported_count": 1, "citation_low_support_count": 1,
    }


@pytest.mark.parametrize("score", [lambda q, d: [], lambda q, d: [float("nan")]])
def test_a_missing_or_invalid_score_is_unavailable(score):
    record = score_citation_pairs(
        (CitationPair("A.", "S1"),), {"S1": "x"}, score=score, relevance=lambda value: value, min_score=0.1,
    )
    assert record.status == "unavailable" and record.metric_fields() == {"citation_support_status": "unavailable"}


def test_no_pair_is_off_and_a_missing_source_is_unavailable():
    assert score_citation_pairs((), {}, score=None, relevance=None, min_score=0.1).status == "off"
    record = score_citation_pairs(
        (CitationPair("A.", "S3"),), {"S1": "x"}, score=lambda q, d: [1.0], relevance=lambda v: v, min_score=0.1,
    )
    assert record.status == "unavailable"


def test_settings_are_off_by_default_and_bounded():
    defaults = CitationSupportSettings.from_environment({})
    assert (defaults.enabled, defaults.min_score, defaults.max_sentences, defaults.timeout_seconds) == (False, 0.1, 8, 5.0)
    assert CitationSupportSettings.from_environment({"RAVEN_CITATION_SUPPORT_ENABLED": "true"}).enabled
    for name, value in (
        ("RAVEN_CITATION_SUPPORT_MIN_SCORE", "1.5"), ("RAVEN_CITATION_SUPPORT_MAX_SENTENCES", "21"),
        ("RAVEN_CITATION_SUPPORT_TIMEOUT_SECONDS", "0.5"), ("RAVEN_CITATION_SUPPORT_ENABLED", "yes"),
    ):
        with pytest.raises(ValueError, match="RAVEN_CITATION_SUPPORT"):
            CitationSupportSettings.from_environment({name: value})


def test_the_status_vocabulary_matches_the_decision_and_the_logging_policy():
    from typing import get_args

    import scr.observability as observability
    from scr.DB.schemas.native_library import CITATION_SUPPORT_STATUSES
    from scr.shared.citation_support import CitationSupportStatus

    assert set(get_args(CitationSupportStatus)) == set(CITATION_SUPPORT_STATUSES)
    assert set(CITATION_SUPPORT_STATUSES) == set(observability._FINITE_VALUES["citation_support_status"])


def test_the_record_round_trips_in_the_decision_and_is_validated():
    import dataclasses

    from scr.DB.schemas.native_library import NativeAnswerDecision

    base = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="valid", valid_citation_count=1,
        unknown_citation_count=0, source_count=1, threshold_status="configured",
        post_processing_status="reranked", query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-library-answer-v11", cited_sentence_count=1, answer_sentence_count=1,
        sentence_count_overflow=False,
    )
    scored = dataclasses.replace(base, **CitationSupportRecord("scored", 1, 0).decision_fields())
    assert NativeAnswerDecision.from_canonical_json(scored.canonical_json) == scored
    unavailable = dataclasses.replace(base, **CitationSupportRecord("unavailable").decision_fields())
    assert NativeAnswerDecision.from_canonical_json(unavailable.canonical_json).citation_supported_count is None
    with pytest.raises(ValueError):
        dataclasses.replace(base, citation_support_status="scored")
    with pytest.raises(ValueError):
        dataclasses.replace(base, citation_support_status="other")


def test_an_uncited_sentence_gets_the_source_that_supports_it() -> None:
    """Plan 2026-11-19 (4.5): only a sentence the model left uncited, only above the floor."""
    from scr.shared.citation_support import attribute_uncited_sentences

    sources = {"S1": "Aqueous humor is produced by the ciliary body.", "S2": "The canal of Schlemm drains it."}

    def score(query, documents):
        # A stand-in reranker: shared words decide.
        words = set(query.lower().split())
        return [float(len(words & set(text.lower().split()))) for text in documents]

    relevance = lambda value: min(1.0, value / 4)  # noqa: E731
    answer = (
        "Aqueous humor is produced by the ciliary body. It drains through the canal of Schlemm [S2]. "
        "Pressure rises when drainage fails.\nThe causes are:"
    )
    out, added = attribute_uncited_sentences(
        answer, sources, score=score, relevance=relevance, min_score=0.75, max_sentences=6,
    )
    assert added == 1
    assert out.startswith("Aqueous humor is produced by the ciliary body [S1].")
    # Already cited, below the floor, or a heading: unchanged.
    assert "Schlemm [S2]." in out and "Pressure rises when drainage fails." in out and out.endswith("The causes are:")
    # A label written after the full stop belongs to that sentence, not the next.
    trailing = "Aqueous humor is produced by the ciliary body. [S1] Pressure rises when drainage fails."
    assert attribute_uncited_sentences(
        trailing, sources, score=score, relevance=relevance, min_score=0.75, max_sentences=6,
    ) == (trailing, 0)
    # The bound on checked sentences holds.
    assert attribute_uncited_sentences(
        answer, sources, score=score, relevance=relevance, min_score=0.75, max_sentences=0 or 1,
    )[1] == 1
