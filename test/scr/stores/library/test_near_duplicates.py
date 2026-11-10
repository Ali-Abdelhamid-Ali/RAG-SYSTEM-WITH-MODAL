"""Near-duplicate excerpts are kept once (Harness² L9, 2026-11-10)."""

from __future__ import annotations

import pytest

from scr.stores.library.near_duplicates import distinct, shingle_overlap, split_distinct
from scr.stores.library.retrieval_context import (
    DEFAULT_NEAR_DUPLICATE_THRESHOLD, RetrievalPostProcessingPolicy, union_ranked_sources,
)

SAME = "At least 2.2 billion people have a near or distance vision impairment worldwide."
REFLOWED = "At least 2.2 billion people have a near or distance vision impairment worldwide ."
OTHER = "Cataract is the leading cause of blindness in low and middle income countries."


def test_overlap_is_structural():
    assert shingle_overlap(SAME, REFLOWED) == 1.0
    assert shingle_overlap(SAME, OTHER) < 0.2
    assert shingle_overlap("", SAME) == 0.0


def test_the_first_of_each_group_stays_and_frees_the_slot():
    items = [("a", SAME), ("b", REFLOWED), ("c", OTHER)]
    kept, skipped = split_distinct(items, text_of=lambda item: item[1], threshold=0.8, limit=2)
    assert [item[0] for item in kept] == ["a", "c"] and [item[0] for item in skipped] == ["b"]
    assert [item[0] for item in distinct(items, text_of=lambda item: item[1], threshold=None, limit=2)] == ["a", "b"]


def test_the_threshold_is_a_setting():
    assert RetrievalPostProcessingPolicy.from_environment({}).near_duplicate_threshold == DEFAULT_NEAR_DUPLICATE_THRESHOLD
    policy = RetrievalPostProcessingPolicy.from_environment({"RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD": "off"})
    assert policy.near_duplicate_threshold is None
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD"):
        RetrievalPostProcessingPolicy.from_environment({"RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD": "1.5"})


def test_two_searches_that_found_the_same_text_keep_it_once():
    from types import SimpleNamespace
    from uuid import uuid4

    def source(text, score):
        return SimpleNamespace(point_id=uuid4(), text=text, reranker_score=score, score=score,
                               fused_rank_score=None, reranker_relevance=None)

    main = [source(SAME, 5.0), source(OTHER, 1.0)]
    extra = [[source(REFLOWED, 4.0)]]
    merged = union_ranked_sources(main, extra, cap=3, near_duplicate_threshold=0.8)
    assert [item.text for item in merged] == [SAME, OTHER]
