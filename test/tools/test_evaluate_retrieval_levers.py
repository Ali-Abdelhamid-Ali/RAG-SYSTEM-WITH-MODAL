from __future__ import annotations

from dataclasses import replace
import json
import math
import sys

import pytest

from tools import evaluate_retrieval_levers as levers
from tools.evaluate_semantic_chunking import hybrid_candidate_ranks


def _chunks(*specs):
    """specs: (source, chunk_index, page, text)"""
    return [levers.Chunk(source=s, chunk_index=i, page=p, text=t) for s, i, p, t in specs]


def _scores(*, dense, rerank, gold, sparse=None, source="a", quote="gold quote"):
    return levers.QuestionScores(
        question_id="q", split="development", language="en", follow_up=False,
        gold_source=source, quote=quote, gold=frozenset(gold),
        dense=tuple(dense), sparse=tuple(sparse or [0.0] * len(dense)), rerank=tuple(rerank),
    )


FOUR = _chunks(("a", 0, 0, "intro"), ("a", 1, 0, "the gold quote is here"), ("a", 2, 1, "later"), ("b", 0, 0, "other source"))


def test_the_reranker_reorders_the_dense_window_and_keep_truncates_it() -> None:
    scores = _scores(dense=[0.9, 0.5, 0.8, 0.7], rerank=[-1.0, 3.0, 0.0, -2.0], gold=[1])
    row = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, rerank_keep=2), scores, FOUR)
    assert row["context_chunks"] == [1, 2]
    assert row["evidence_rank"] == 1
    no_rerank = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, rerank_candidates=0), scores, FOUR)
    assert no_rerank["context_chunks"] == [0, 2, 3, 1]
    assert no_rerank["evidence_rank"] == 4


def test_a_rerank_window_smaller_than_the_gold_dense_rank_cannot_recover_it() -> None:
    scores = _scores(dense=[0.9, 0.5, 0.8, 0.7], rerank=[-1.0, 3.0, 0.0, -2.0], gold=[1])
    row = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, rerank_candidates=3, rerank_keep=3), scores, FOUR)
    assert 1 not in row["context_chunks"]
    assert row["evidence_rank"] is None


def test_the_dense_cutoff_drops_a_reranked_source_after_reranking() -> None:
    scores = _scores(dense=[0.9, 0.40, 0.8, 0.7], rerank=[-1.0, 3.0, 0.0, -2.0], gold=[1])
    row = levers.simulate(levers.LeverConfig(name="t"), scores, FOUR)
    assert 1 not in row["context_chunks"]
    assert row["evidence_rank"] is None


def test_the_byte_budget_can_truncate_the_gold_quote_away() -> None:
    chunks = _chunks(("a", 0, 0, "x" * 90), ("a", 1, 0, "padding " * 3 + "the gold quote"))
    scores = _scores(dense=[0.9, 0.8], rerank=[2.0, 1.0], gold=[1])
    row = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, max_context_bytes=100), scores, chunks)
    assert row["context_chunks"] == [0, 1]
    assert row["evidence_rank"] is None
    assert row["gold_quote_truncated_away"] is True
    roomy = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, max_context_bytes=1_000), scores, chunks)
    assert roomy["evidence_rank"] == 2


def test_per_version_limit_cuts_candidates_before_reranking() -> None:
    chunks = _chunks(*[("a", i, 0, f"chunk {i}" + (" gold quote" if i == 2 else "")) for i in range(3)])
    scores = _scores(dense=[0.9, 0.8, 0.7], rerank=[0.0, 0.0, 5.0], gold=[2])
    limited = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, per_version_limit=2), scores, chunks)
    assert limited["evidence_rank"] is None
    assert levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, per_version_limit=3), scores, chunks)["evidence_rank"] == 1


def test_hybrid_fusion_matches_the_existing_evaluator_and_k_changes_the_order() -> None:
    dense = [0.9, 0.8, 0.1, 0.2]
    sparse = [0.0, 0.1, 0.9, 0.8]
    scores = _scores(dense=dense, sparse=sparse, rerank=[0.0] * 4, gold=[1])
    config = levers.LeverConfig(name="t", retrieval="hybrid", dense_min_score=None, rerank_candidates=0)
    order = levers.simulate(config, scores, FOUR)["context_chunks"]
    ranks = hybrid_candidate_ranks(dense_scores=dense, sparse_scores=sparse)
    expected = sorted(set().union(*ranks), key=lambda i: (-sum(1 / (2 + r[i]) for r in ranks if i in r), i))
    assert order == expected


def test_a_small_rrf_k_favours_a_single_list_winner_and_a_large_k_favours_agreement() -> None:
    chunks = _chunks(("a", 0, 0, "dense only"), ("a", 1, 0, "both lists"), ("a", 2, 0, "sparse winner"))
    scores = _scores(dense=[0.9, 0.8, 0.1], sparse=[0.0, 0.5, 0.9], rerank=[0.0] * 3, gold=[1])
    config = levers.LeverConfig(name="t", retrieval="hybrid", dense_min_score=None, rerank_candidates=0)
    assert levers.simulate(replace(config, rrf_k=1), scores, chunks)["context_chunks"] == [2, 0, 1]
    assert levers.simulate(replace(config, rrf_k=60), scores, chunks)["context_chunks"] == [2, 1, 0]


def test_neighbours_are_interleaved_after_their_seed_and_respect_the_per_seed_limit() -> None:
    chunks = _chunks(("a", 0, 0, "zero"), ("a", 1, 0, "one gold quote"), ("a", 2, 0, "two"), ("b", 0, 0, "bee"))
    scores = _scores(dense=[0.5, 0.9, 0.6, 0.8], rerank=[-5.0, 3.0, -5.0, 2.0], gold=[1])
    base = levers.LeverConfig(name="t", dense_min_score=None, rerank_keep=2)
    assert levers.simulate(base, scores, chunks)["context_chunks"] == [1, 3]
    both = levers.simulate(replace(base, neighbor_seeds=1, neighbors_per_seed=2), scores, chunks)
    assert both["context_chunks"] == [1, 2, 0, 3]  # neighbours ordered by dense score
    previous_only = levers.simulate(replace(base, neighbor_seeds=1, neighbors_per_seed=1), scores, chunks)
    assert previous_only["context_chunks"] == [1, 0, 3]


def test_diversity_defers_a_concentrated_page_but_never_moves_a_pageless_chunk() -> None:
    chunks = _chunks(("a", 0, 0, "p0 first"), ("a", 1, 0, "p0 second"), ("a", 2, None, "spans pages"), ("a", 3, 1, "p1 gold quote"))
    scores = _scores(dense=[0.9, 0.8, 0.7, 0.6], rerank=[4.0, 3.0, 2.0, 1.0], gold=[3])
    row = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, diversity_max_per_page=1), scores, chunks)
    assert row["context_chunks"] == [0, 2, 3, 1]
    assert row["evidence_rank"] == 3


def test_oracle_source_selection_excludes_other_sources() -> None:
    scores = _scores(dense=[0.9, 0.5, 0.8, 0.95], rerank=[-1.0, 3.0, 0.0, 9.0], gold=[1])
    row = levers.simulate(levers.LeverConfig(name="t", dense_min_score=None, source_filter="gold_source"), scores, FOUR)
    assert 3 not in row["context_chunks"]
    assert row["off_source_chunks"] == 0


@pytest.mark.parametrize(
    "mutation",
    [
        {"retrieval": "hybrid"},  # keeps the dense cutoff, which production refuses on hybrid
        {"retrieval": "sparse"},
        {"retrieval": "hybrid", "dense_min_score": None, "neighbor_seeds": 1, "neighbors_per_seed": 1},
        {"rerank_candidates": 0, "rerank_min_relevance": 0.1},
        {"rerank_min_relevance": 0.1, "neighbor_seeds": 1, "neighbors_per_seed": 1},
        {"rerank_keep": 6, "rerank_candidates": 5},
        {"rrf_k": 0},
        {"source_filter": "course"},
        {"retrieval": "bm25"},
    ],
)
def test_configurations_production_refuses_are_refused_rather_than_scored(mutation) -> None:
    with pytest.raises(ValueError):
        replace(levers.LeverConfig(name="t"), **mutation).validate()


def test_exact_mcnemar_matches_the_binomial_tail() -> None:
    assert levers.exact_mcnemar(0, 0) == 1.0
    assert levers.exact_mcnemar(5, 0) == pytest.approx(0.0625)
    assert levers.exact_mcnemar(0, 6) == pytest.approx(0.03125)
    assert levers.exact_mcnemar(3, 3) == 1.0
    assert levers.minimum_discordant_for_significance() == 6


def test_sign_flip_is_exact_for_small_samples_and_agrees_with_mcnemar_on_unit_differences() -> None:
    assert levers.sign_flip_p([0.0, 0.0]) == 1.0
    assert levers.sign_flip_p([1.0] * 5 + [0.0] * 21) == pytest.approx(levers.exact_mcnemar(5, 0))
    assert levers.sign_flip_p([1.0, -1.0]) == 1.0
    many = [0.5] * 30
    assert levers.sign_flip_p(many, resamples=2_000) < 0.01


def test_wilson_and_bootstrap_intervals_are_sane() -> None:
    low, high = levers.wilson_interval(26, 26)
    assert high == pytest.approx(1.0) and low == pytest.approx(0.8713, abs=1e-3)
    low, high = levers.wilson_interval(0, 26)
    assert low == pytest.approx(0.0, abs=1e-12) and high == pytest.approx(0.1287, abs=1e-3)
    values = [1.0] * 20 + [0.5] * 6
    first = levers.bootstrap_mean_interval(values, resamples=2_000)
    assert first == levers.bootstrap_mean_interval(values, resamples=2_000)
    assert first[0] <= sum(values) / len(values) <= first[1]
    with pytest.raises(ValueError):
        levers.wilson_interval(3, 2)


def test_holm_adjustment_is_monotone_and_bounded() -> None:
    adjusted = levers.holm_adjust([0.01, 0.04, 0.03, 0.5])
    assert adjusted == pytest.approx([0.04, 0.09, 0.09, 0.5])


def test_chance_baseline_for_one_gold_chunk_among_eight() -> None:
    chance = levers.chance_baseline([1], 8)
    assert chance["expected_recall_at_1"] == pytest.approx(1 / 8)
    assert chance["expected_recall_at_5"] == pytest.approx(5 / 8)
    assert chance["expected_mrr"] == pytest.approx(sum(1 / r for r in range(1, 9)) / 8)


def test_paired_comparison_reports_per_question_changes_and_refuses_misaligned_rows() -> None:
    base = [{"question_id": "a", "evidence_rank": 1}, {"question_id": "b", "evidence_rank": 2}]
    cand = [{"question_id": "a", "evidence_rank": 1}, {"question_id": "b", "evidence_rank": 1}]
    paired = levers.paired_comparison(base, cand)
    assert paired["mrr_difference"] == pytest.approx(0.25)
    assert paired["recall_at_1"] == {"improved": 1, "worsened": 0, "exact_mcnemar_p": 1.0}
    assert paired["changed_questions"] == [{"question_id": "b", "baseline_rank": 2, "candidate_rank": 1}]
    with pytest.raises(ValueError):
        levers.paired_comparison(base, list(reversed(cand)))


def test_live_artifact_rows_use_the_page_anchor_rule_and_refuse_failed_runs(tmp_path) -> None:
    questions = {
        "g": {"split": "development", "source_page_anchor_ids": ["s:p1"]},
        "o": {"split": "development", "source_page_anchor_ids": [], "question_type": "out_of_scope"},
    }
    artifact = {"responses": [
        {"id": "g", "status": "retrieved", "post_processing_status": "reranked",
         "retrieval_hits": [{"source_page_anchor_id": "s:p0"}, {"source_page_anchor_id": "s:p1"}]},
        {"id": "o", "status": "no_context", "post_processing_status": "vector_baseline", "retrieval_hits": []},
    ]}
    path = tmp_path / "live.json"
    path.write_text(json.dumps(artifact))
    rows = levers.live_artifact_rows(path, questions)
    assert rows["grounded"] == [{"question_id": "g", "split": "development", "evidence_rank": 2, "context_size": 2}]
    assert rows["out_of_scope"] == [{"question_id": "o", "refused": True, "sources_returned": 0}]
    assert rows["post_processing_status"] == ["reranked", "vector_baseline"]
    artifact["responses"][0]["status"] = "failed"
    path.write_text(json.dumps(artifact))
    with pytest.raises(ValueError, match="failed rows"):
        levers.live_artifact_rows(path, questions)


def test_replay_live_agreement_counts_rank_and_top1_matches() -> None:
    replay = [{"question_id": "a", "evidence_rank": 1}, {"question_id": "b", "evidence_rank": 3}, {"question_id": "c", "evidence_rank": 1}]
    live = [{"question_id": "a", "evidence_rank": 1}, {"question_id": "b", "evidence_rank": 2}]
    agreement = levers.replay_live_agreement(replay, live)
    assert agreement["questions"] == 2
    assert agreement["same_rank"] == 1
    assert agreement["same_top1_outcome"] == 2


@pytest.mark.parametrize("name", ["existing.json", "../escape.json", "nested/out.json"])
def test_main_never_overwrites_evidence_or_writes_outside_the_cache(tmp_path, monkeypatch, name) -> None:
    (tmp_path / "existing.json").write_text("{}")
    monkeypatch.setattr(levers, "CACHE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["evaluate_retrieval_levers.py", "--output", name])
    with pytest.raises(ValueError, match="never overwritten"):
        levers.main()
    assert (tmp_path / "existing.json").read_text() == "{}"


def test_the_lever_grid_is_valid_named_uniquely_and_anchored_on_the_adopted_policy() -> None:
    grid = levers.lever_grid()
    names = [config.name for _family, config in grid]
    assert len(names) == len(set(names))
    assert grid[0] == ("baseline", levers.LeverConfig(name="adopted"))
    adopted = grid[0][1]
    assert (adopted.retrieval, adopted.rerank_candidates, adopted.rerank_keep, adopted.dense_min_score) == ("dense", 50, 5, 0.412449)
    assert (adopted.max_sources, adopted.max_context_bytes, adopted.per_version_limit) == (8, 8_000, 8)
    for _family, config in grid:
        config.validate()
    assert math.isclose(levers.sigmoid(0.0), 0.5)
