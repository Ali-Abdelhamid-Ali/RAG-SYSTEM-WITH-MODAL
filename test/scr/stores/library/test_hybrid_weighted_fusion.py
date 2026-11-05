"""BGE-M3 weighted dense+sparse fusion (2026-11-05).

M3-Embedding (Chen et al. 2024, Sec. 4.1): ``w_dense * s_dense + w_lex * s_lex``
with ``w_dense=1, w_lex=0.3`` for MIRACL and cross-lingual MKQA, where
lexical matching finds few shared terms across languages.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from scr.stores.library.hybrid_qdrant import (
    HYBRID_UNIVERSITY_COLLECTION,
    HybridQdrantError,
    HybridRawSearchHit,
    fuse_global_rrf,
    fuse_global_weighted,
)
from scr.stores.library.search_pipeline import HybridFusionSettings
from test.scr.stores.library.test_hybrid_qdrant import _point


_PAYLOADS: dict = {}


def _hit(point, score, vector):
    # One valid public hybrid payload per point (the same for both vectors).
    payload = _PAYLOADS.setdefault(point, _point(HYBRID_UNIVERSITY_COLLECTION).payload)
    return HybridRawSearchHit(id=point, score=score, payload=payload,
                              collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=vector)


def test_a_cross_lingual_dense_match_is_not_out_voted_by_lexical_noise():
    # An Arabic question on an English passage: the right passage is found by
    # dense only; three lexical-only hits share a stray token with the query.
    right = uuid4()
    noise = [uuid4() for _ in range(3)]
    dense = [_hit(right, 0.62, "dense")] + [_hit(point, 0.20, "dense") for point in noise[:1]]
    sparse = [_hit(point, 0.25 - 0.01 * index, "sparse") for index, point in enumerate(noise)]

    weighted = fuse_global_weighted(dense_hits=dense, sparse_hits=sparse, limit=2, dense_weight=1.0, sparse_weight=0.3)
    assert weighted[0].id == right and weighted[0].score_basis == "weighted-v1"
    assert weighted[0].fused_rank_score == pytest.approx(0.62)

    # Equal-vote RRF puts lexical noise on top and can drop the right passage.
    rrf = fuse_global_rrf(dense_hits=dense, sparse_hits=sparse, limit=2, k=2)
    assert rrf[0].id != right


def test_both_scores_add_and_a_non_positive_sum_is_dropped():
    both, negative = uuid4(), uuid4()
    hits = fuse_global_weighted(
        dense_hits=[_hit(both, 0.5, "dense"), _hit(negative, -0.2, "dense")],
        sparse_hits=[_hit(both, 0.4, "sparse")], limit=10, dense_weight=1.0, sparse_weight=0.3,
    )
    assert [hit.id for hit in hits] == [both]
    assert hits[0].fused_rank_score == pytest.approx(0.5 + 0.3 * 0.4)
    assert (hits[0].dense_score, hits[0].sparse_score) == (0.5, 0.4)


def test_invalid_weights_are_refused():
    with pytest.raises(HybridQdrantError):
        fuse_global_weighted(dense_hits=[], sparse_hits=[], limit=5, dense_weight=0, sparse_weight=0)
    with pytest.raises(HybridQdrantError):
        fuse_global_weighted(dense_hits=[], sparse_hits=[], limit=5, dense_weight=-1, sparse_weight=0.3)


def test_the_fusion_setting_defaults_to_the_papers_weights_and_validates():
    assert HybridFusionSettings.from_environment({}) == HybridFusionSettings("weighted", 1.0, 0.3)
    assert HybridFusionSettings.from_environment({"RAVEN_LIBRARY_HYBRID_FUSION": "rrf"}).fusion == "rrf"
    with pytest.raises(ValueError):
        HybridFusionSettings.from_environment({"RAVEN_LIBRARY_HYBRID_FUSION": "max"})
    with pytest.raises(ValueError):
        HybridFusionSettings.from_environment({"RAVEN_LIBRARY_HYBRID_SPARSE_WEIGHT": "x"})
