"""Offline retrieval-lever replay with paired uncertainty; zero model calls.

Run with PYTHONPATH=. .venv/bin/python tools/evaluate_retrieval_levers.py --output NEW.json

This extends the existing cache-only evaluators rather than replacing them:
query construction, cached BGE vectors, gold-anchor matching and hybrid
candidate membership come from ``tools/evaluate_semantic_chunking.py``; cached
reranker logits come from ``tools/evaluate_chunk_reranking.py``; prompt-budget
truncation is the production ``scr.prompt_budget`` implementation. A cache miss
raises before any request could be formed, exactly as in those evaluators.

What the replay mirrors (see the cited production code in the report):
dense per-version top-k then global top-k, global RRF with zero-based ranks,
bounded rerank window and keep, manifest-adjacent neighbours interleaved after
their seed, page-diversity deferral, then source assembly with the dense
cutoff, the reranker-relevance cutoff, ``max_sources`` and the UTF-8 byte
budget. Every configuration is reported per question, and every comparison
against the adopted policy carries a paired test, never only a mean.

Nothing here changes a production parameter. The report is evidence for a
separate, reviewed decision.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
from itertools import product
import json
import math
from pathlib import Path
import random
from typing import Sequence

from scr.prompt_budget import CONSERVATIVE_TOKEN_COUNTER, truncate_to_token_budget
from tools.evaluate_chunk_reranking import _cached_rerank
from tools.evaluate_semantic_chunking import (
    CACHE,
    ROOT,
    CachedBGE,
    canonical,
    cosine,
    evaluation_query,
    hybrid_candidate_ranks,
)

#: The adopted isolated policy (frozen-dense-rerank-v1): raw-dense cutoff.
ADOPTED_DENSE_MIN_SCORE = 0.412449
BOOTSTRAP_RESAMPLES = 10_000
SEED = 20261005
#: The chunk files the existing rerank evaluator reads; their texts key the
#: cached reranker responses, so the replay cannot drift onto other chunks.
CORPORA = {
    "recursive_700_200": "comparison-v3-development-recursive_700_200-chunks.json",
    "semantic_256_0.45": "comparison-v3-development-semantic_256_0.45-chunks.json",
}


@dataclass(frozen=True)
class LeverConfig:
    """One retrieval configuration; defaults are the adopted production policy."""

    name: str
    corpus: str = "recursive_700_200"
    retrieval: str = "dense"  # dense | sparse | hybrid
    rrf_k: int = 2
    per_version_limit: int = 8
    search_limit: int = 50
    rerank_candidates: int = 50  # 0 disables reranking
    rerank_keep: int = 5
    dense_min_score: float | None = ADOPTED_DENSE_MIN_SCORE
    rerank_min_relevance: float | None = None
    neighbor_seeds: int = 0
    neighbors_per_seed: int = 0
    diversity_max_per_page: int | None = None
    source_filter: str = "all"  # all | gold_source (oracle selection upper bound)
    max_sources: int = 8
    max_context_bytes: int = 8_000

    def validate(self) -> None:
        """Refuse combinations production refuses, instead of inventing a result."""
        if self.retrieval not in {"dense", "sparse", "hybrid"}:
            raise ValueError("retrieval mode is invalid")
        if self.rrf_k < 1:
            raise ValueError("RRF k must be positive with zero-based ranks")
        if self.retrieval != "dense" and self.dense_min_score is not None:
            # retrieval_context._authorized_sources: "dense calibration cannot filter hybrid results"
            raise ValueError("dense calibration cannot filter non-dense results")
        if self.retrieval != "dense" and self.neighbor_seeds:
            # raven_job_service: "hybrid library neighbors are not implemented"
            raise ValueError("neighbours are dense-only")
        if self.rerank_min_relevance is not None and not self.rerank_candidates:
            raise ValueError("a reranker threshold requires reranking")
        if self.rerank_min_relevance is not None and self.neighbor_seeds:
            # neighbour hits carry no reranker score; production raises
            raise ValueError("calibrated retrieval requires reranker scores for every source")
        if self.rerank_candidates and not 1 <= self.rerank_keep <= self.rerank_candidates:
            raise ValueError("rerank keep is invalid")
        if self.source_filter not in {"all", "gold_source"}:
            raise ValueError("source filter is invalid")


@dataclass(frozen=True)
class Chunk:
    source: str
    chunk_index: int
    page: int | None  # None for a chunk spanning pages; diversity leaves it in place
    text: str


@dataclass(frozen=True)
class QuestionScores:
    question_id: str
    split: str
    language: str
    follow_up: bool
    gold_source: str
    quote: str
    gold: frozenset[int]
    dense: tuple[float, ...]
    sparse: tuple[float, ...]
    rerank: tuple[float, ...]


def sigmoid(value: float) -> float:
    return 1.0 / (1.0 + math.exp(-value))


def _retrieval_order(config: LeverConfig, scores: QuestionScores, chunks: Sequence[Chunk], eligible: Sequence[int]) -> list[int]:
    if config.retrieval == "dense":
        by_source: dict[str, list[int]] = {}
        for index in eligible:
            by_source.setdefault(chunks[index].source, []).append(index)
        pooled = []
        for members in by_source.values():
            pooled.extend(sorted(members, key=lambda i: (-scores.dense[i], i))[: config.per_version_limit])
        return sorted(pooled, key=lambda i: (-scores.dense[i], i))[: config.search_limit]
    dense_ranks, sparse_ranks = hybrid_candidate_ranks(
        dense_scores=[scores.dense[i] for i in eligible],
        sparse_scores=[scores.sparse[i] for i in eligible],
        limit=config.search_limit,
    )
    if config.retrieval == "sparse":
        return [eligible[local] for local, _rank in sorted(sparse_ranks.items(), key=lambda item: item[1])]
    fused: dict[int, float] = {}
    for ranks in (dense_ranks, sparse_ranks):
        for local, rank in ranks.items():
            fused[local] = fused.get(local, 0.0) + 1.0 / (config.rrf_k + rank)
    return [eligible[local] for local in sorted(fused, key=lambda local: (-fused[local], eligible[local]))][: config.search_limit]


def simulate(config: LeverConfig, scores: QuestionScores, chunks: Sequence[Chunk]) -> dict:
    """Replay one question through one configuration and score the prompt context."""
    config.validate()
    eligible = [i for i, chunk in enumerate(chunks) if config.source_filter == "all" or chunk.source == scores.gold_source]
    ordered = _retrieval_order(config, scores, chunks, eligible)
    reranked = bool(config.rerank_candidates)
    if reranked:
        window = ordered[: config.rerank_candidates]
        ordered = [i for _pos, i in sorted(enumerate(window), key=lambda item: (-scores.rerank[item[1]], item[0]))][: config.rerank_keep]
    if config.neighbor_seeds and config.neighbors_per_seed:
        seeds = ordered[: config.neighbor_seeds]
        by_position = {(chunks[i].source, chunks[i].chunk_index): i for i in eligible}
        found: list[int] = []
        seen = set(seeds)
        for seed in seeds:
            index = chunks[seed].chunk_index
            wanted = tuple(n for n in (index - 1, index + 1) if n >= 0)[: config.neighbors_per_seed]
            hits = [by_position[(chunks[seed].source, n)] for n in wanted if (chunks[seed].source, n) in by_position]
            for hit in sorted(hits, key=lambda i: (-scores.dense[i], i)):
                if hit not in seen:
                    seen.add(hit)
                    found.append(hit)
        attach: dict[int, list[int]] = {}
        kept = set(ordered)
        for neighbour in found:
            if neighbour in kept:
                continue
            for seed in seeds:
                if chunks[seed].source == chunks[neighbour].source and abs(chunks[seed].chunk_index - chunks[neighbour].chunk_index) == 1:
                    attach.setdefault(seed, []).append(neighbour)
                    break
        expanded: list[int] = []
        for hit in ordered:
            if hit not in expanded:
                expanded.append(hit)
            for neighbour in attach.get(hit, ()):
                if neighbour not in expanded:
                    expanded.append(neighbour)
        ordered = expanded
    if config.diversity_max_per_page is not None:
        preferred, deferred, per_page = [], [], {}
        for hit in ordered:
            key = (chunks[hit].source, chunks[hit].page)
            if chunks[hit].page is None:
                preferred.append(hit)  # production: an absent page keeps its rank position
            elif per_page.get(key, 0) < config.diversity_max_per_page:
                preferred.append(hit)
                per_page[key] = per_page.get(key, 0) + 1
            else:
                deferred.append(hit)
        ordered = preferred + deferred
    context: list[dict] = []
    consumed = 0
    for hit in ordered:
        if config.dense_min_score is not None and scores.dense[hit] < config.dense_min_score:
            continue
        if config.rerank_min_relevance is not None and sigmoid(scores.rerank[hit]) < config.rerank_min_relevance:
            continue
        remaining = config.max_context_bytes - consumed
        if remaining <= 0 or len(context) >= config.max_sources:
            break
        bounded = truncate_to_token_budget(chunks[hit].text.strip(), remaining, CONSERVATIVE_TOKEN_COUNTER)
        if not bounded:
            continue
        consumed += CONSERVATIVE_TOKEN_COUNTER.count(bounded)
        context.append({"chunk": hit, "truncated": bounded != chunks[hit].text.strip(),
                        "quote_intact": hit in scores.gold and scores.quote in canonical(bounded)})
    rank = next((position + 1 for position, item in enumerate(context) if item["quote_intact"]), None)
    gold_cut = any(item["chunk"] in scores.gold and not item["quote_intact"] for item in context)
    return {
        "question_id": scores.question_id,
        "split": scores.split,
        "evidence_rank": rank,
        "context_size": len(context),
        "context_bytes": consumed,
        "off_source_chunks": sum(chunks[item["chunk"]].source != scores.gold_source for item in context),
        "gold_quote_truncated_away": gold_cut and rank is None,
        "context_chunks": [item["chunk"] for item in context],
    }


# --- statistics --------------------------------------------------------------

def wilson_interval(successes: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if n <= 0 or not 0 <= successes <= n:
        raise ValueError("proportion is invalid")
    p = successes / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def bootstrap_mean_interval(values: Sequence[float], *, resamples: int = BOOTSTRAP_RESAMPLES, seed: int = SEED) -> tuple[float, float]:
    """Percentile bootstrap 95% interval of a mean (paired when given differences)."""
    if not values:
        raise ValueError("bootstrap requires values")
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(resamples))
    return means[int(0.025 * resamples)], means[int(math.ceil(0.975 * resamples)) - 1]


def exact_mcnemar(improved: int, worsened: int) -> float:
    """Two-sided exact McNemar (binomial on discordant pairs)."""
    if improved < 0 or worsened < 0:
        raise ValueError("discordant counts are invalid")
    m = improved + worsened
    if m == 0:
        return 1.0
    tail = sum(math.comb(m, i) for i in range(min(improved, worsened) + 1)) / 2 ** m
    return min(1.0, 2 * tail)


def sign_flip_p(differences: Sequence[float], *, resamples: int = 200_000, seed: int = SEED) -> float:
    """Two-sided paired sign-flip permutation p-value for a mean difference.

    Exact over all 2^m sign assignments of the m non-zero differences when
    m <= 16; otherwise a seeded Monte Carlo estimate.
    """
    nonzero = [d for d in differences if abs(d) > 1e-12]
    if not nonzero:
        return 1.0
    observed = abs(sum(nonzero)) - 1e-12
    m = len(nonzero)
    if m <= 16:
        hits = 0
        for mask in range(2 ** m):
            total = sum(d if (mask >> bit) & 1 else -d for bit, d in enumerate(nonzero))
            hits += abs(total) >= observed
        return hits / 2 ** m
    rng = random.Random(seed)
    hits = sum(abs(sum(d if rng.random() < 0.5 else -d for d in nonzero)) >= observed for _ in range(resamples))
    return (hits + 1) / (resamples + 1)


def holm_adjust(p_values: Sequence[float]) -> list[float]:
    order = sorted(range(len(p_values)), key=lambda i: p_values[i])
    adjusted = [0.0] * len(p_values)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[index]))
        adjusted[index] = running
    return adjusted


def minimum_discordant_for_significance(alpha: float = 0.05) -> int:
    """Smallest one-directional discordant count an exact McNemar can call significant."""
    m = 1
    while exact_mcnemar(m, 0) >= alpha:
        m += 1
    return m


def reciprocal(rank: int | None) -> float:
    return 1.0 / rank if rank else 0.0


def summarize(rows: Sequence[dict]) -> dict:
    n = len(rows)
    hit1 = sum(r["evidence_rank"] == 1 for r in rows)
    hit5 = sum(r["evidence_rank"] is not None and r["evidence_rank"] <= 5 for r in rows)
    in_context = sum(r["evidence_rank"] is not None for r in rows)
    rr = [reciprocal(r["evidence_rank"]) for r in rows]
    return {
        "n": n,
        "recall_at_1": hit1 / n, "recall_at_1_wilson95": wilson_interval(hit1, n),
        "recall_at_5": hit5 / n, "recall_at_5_wilson95": wilson_interval(hit5, n),
        "context_recall": in_context / n, "context_recall_wilson95": wilson_interval(in_context, n),
        "mrr": sum(rr) / n, "mrr_bootstrap95": bootstrap_mean_interval(rr),
        "mean_context_size": sum(r["context_size"] for r in rows) / n,
        "mean_off_source_chunks": sum(r["off_source_chunks"] for r in rows) / n,
        "gold_quote_truncated_away": sum(r["gold_quote_truncated_away"] for r in rows),
    }


def paired_comparison(baseline: Sequence[dict], candidate: Sequence[dict]) -> dict:
    """Per-question paired evidence for candidate minus baseline."""
    if [r["question_id"] for r in baseline] != [r["question_id"] for r in candidate]:
        raise ValueError("paired comparison requires the same questions in the same order")
    differences = [reciprocal(c["evidence_rank"]) - reciprocal(b["evidence_rank"]) for b, c in zip(baseline, candidate)]
    def discordant(predicate):
        better = sum(predicate(c) and not predicate(b) for b, c in zip(baseline, candidate))
        worse = sum(predicate(b) and not predicate(c) for b, c in zip(baseline, candidate))
        return {"improved": better, "worsened": worse, "exact_mcnemar_p": exact_mcnemar(better, worse)}
    return {
        "mrr_difference": sum(differences) / len(differences),
        "mrr_difference_bootstrap95": bootstrap_mean_interval(differences),
        "mrr_sign_flip_p": sign_flip_p(differences),
        "questions_rank_improved": sum(d > 1e-12 for d in differences),
        "questions_rank_worsened": sum(d < -1e-12 for d in differences),
        "recall_at_1": discordant(lambda r: r["evidence_rank"] == 1),
        "recall_at_5": discordant(lambda r: r["evidence_rank"] is not None and r["evidence_rank"] <= 5),
        "context_recall": discordant(lambda r: r["evidence_rank"] is not None),
        "changed_questions": [
            {"question_id": b["question_id"], "baseline_rank": b["evidence_rank"], "candidate_rank": c["evidence_rank"]}
            for b, c in zip(baseline, candidate) if b["evidence_rank"] != c["evidence_rank"]
        ],
    }


def chance_baseline(gold_counts: Sequence[int], corpus_size: int) -> dict:
    """Expected metrics of a uniformly random ranking (one draw per question)."""
    def first_hit(m: int, rank: int) -> float:
        # probability the first gold chunk sits at ``rank`` among N with m gold
        return math.comb(corpus_size - rank, m - 1) / math.comb(corpus_size, m)
    mrr = [sum(first_hit(m, r) / r for r in range(1, corpus_size - m + 2)) for m in gold_counts]
    at5 = [sum(first_hit(m, r) for r in range(1, min(5, corpus_size - m + 1) + 1)) for m in gold_counts]
    at1 = [m / corpus_size for m in gold_counts]
    n = len(gold_counts)
    return {"corpus_size": corpus_size, "expected_recall_at_1": sum(at1) / n, "expected_recall_at_5": sum(at5) / n, "expected_mrr": sum(mrr) / n}


# --- cache loading ----------------------------------------------------------

def load_corpus(name: str) -> list[Chunk]:
    raw = json.loads((CACHE / CORPORA[name]).read_text())
    per_source: dict[str, int] = {}
    chunks = []
    for item in raw:
        metadata = item["metadata"]
        if "retrieval_text" in metadata:
            raise ValueError("contextual chunk files are outside this replay")
        source = metadata["source"]
        position = per_source.get(source, 0)
        per_source[source] = position + 1
        chunks.append(Chunk(source=source, chunk_index=int(metadata.get("chunk_index", position)), page=metadata["page"] if isinstance(metadata.get("page"), int) else None, text=item["text"]))
    return chunks


def load_question_scores(chunks: Sequence[Chunk], questions: Sequence[dict], bge: CachedBGE, rerank_cache: dict) -> list[QuestionScores]:
    texts = [chunk.text for chunk in chunks]
    chunk_entries = bge.entries(texts)
    queries = [evaluation_query(q, mode="historical_raw") for q in questions]
    query_entries = bge.entries(queries)
    result = []
    for question, query, entry in zip(questions, queries, query_entries):
        weights = dict(zip(entry["sparse_embedding"]["indices"], entry["sparse_embedding"]["values"]))
        sparse = tuple(sum(weights.get(i, 0) * v for i, v in zip(e["sparse_embedding"]["indices"], e["sparse_embedding"]["values"])) for e in chunk_entries)
        dense = tuple(cosine(entry["embedding"], e["embedding"]) for e in chunk_entries)
        values = _cached_rerank(rerank_cache, {"model": "bge-reranker-v2-m3", "query": query, "documents": texts})
        rerank = tuple(float(item["relevance_score"]) for item in values)
        gold_evidence = question["gold_evidence"]
        source = gold_evidence["source_page_anchor_id"].split(":")[0]
        quote = canonical(gold_evidence["quote_anchor"])
        gold = frozenset(i for i, chunk in enumerate(chunks) if chunk.source == source and quote in canonical(chunk.text))
        result.append(QuestionScores(
            question_id=question["id"], split=question["split"], language=question.get("language", ""),
            follow_up=bool(question.get("context")), gold_source=source, quote=quote, gold=gold,
            dense=dense, sparse=sparse, rerank=rerank,
        ))
    return result


def separability(scores: Sequence[QuestionScores], chunks: Sequence[Chunk]) -> dict:
    """Can one global sigmoid cutoff keep every gold chunk and drop every off-source one?"""
    gold = [sigmoid(q.rerank[i]) for q in scores for i in q.gold]
    off_source = [sigmoid(q.rerank[i]) for q in scores for i, c in enumerate(chunks) if c.source != q.gold_source]
    same_source_other = [sigmoid(q.rerank[i]) for q in scores for i, c in enumerate(chunks) if c.source == q.gold_source and i not in q.gold]
    dense_gold = [q.dense[i] for q in scores for i in q.gold]
    dense_off = [q.dense[i] for q in scores for i, c in enumerate(chunks) if c.source != q.gold_source]
    return {
        "rerank_sigmoid_min_gold": min(gold), "rerank_sigmoid_max_off_source": max(off_source),
        "rerank_sigmoid_max_same_source_non_gold": max(same_source_other) if same_source_other else None,
        "rerank_gold_vs_off_source_separable": max(off_source) < min(gold),
        "off_source_above_min_gold": sum(v >= min(gold) for v in off_source), "off_source_pairs": len(off_source),
        "dense_min_gold": min(dense_gold), "dense_max_off_source": max(dense_off),
        "dense_gold_vs_off_source_separable": max(dense_off) < min(dense_gold),
        "gold_dense_below_adopted_cutoff": sum(v < ADOPTED_DENSE_MIN_SCORE for v in dense_gold),
        "off_source_dense_at_or_above_adopted_cutoff": sum(v >= ADOPTED_DENSE_MIN_SCORE for v in dense_off),
    }


#: Already-paid live retrieval artifacts (runtime-parity queries, real Qdrant).
#: Re-reading them costs nothing. Each pair is (label, baseline, candidate).
LIVE_DIR = ROOT / ".cache/isolated-evaluation-output"
LIVE_ADOPTED_DEVELOPMENT = "retrieval-dense-rerank-calibrated-final-code-v1.7-development-20261003.json"
LIVE_ADOPTED_HELD_OUT = "retrieval-dense-rerank-calibrated-final-code-v1.7-heldout-20261003.json"
LIVE_PAIRS = (
    ("rerank_off_vs_on_same_final_code", "retrieval-dense-calibrated-final-code-v1.7-development-20261003.json", LIVE_ADOPTED_DEVELOPMENT),
    ("documented_hybrid_vs_adopted", LIVE_ADOPTED_DEVELOPMENT, "retrieval-hybrid-rrf-v1.7-development-fixed-20261003.json"),
    ("dense_cutoff_vs_uncalibrated_no_rerank", "retrieval-baseline-v1.7-control-development-warm-fixed.json", "retrieval-dense-calibrated-v1.7-development-warm-20261003.json"),
    ("neighbours_vs_dense_calibrated_no_rerank", "retrieval-dense-calibrated-v1.7-development-warm-20261003.json", "retrieval-dense-neighbors-calibrated-v1.7-development-20261003.json"),
    ("diversity_vs_dense_calibrated_no_rerank", "retrieval-dense-calibrated-v1.7-development-warm-20261003.json", "retrieval-dense-diversity-calibrated-v1.7-development-20261003.json"),
)


def live_artifact_rows(path: Path, questions_by_id: dict) -> dict:
    """Per-question prompt-source ranks from one live artifact.

    Uses the rule of ``test/evaluation/ophthalmology_metrics.py``: the first
    prompt source whose page anchor is one of the question's gold anchors.
    Page-anchor relevance is coarser than the replay's quote-in-chunk rule.
    """
    payload = json.loads(path.read_text(encoding="utf-8"))
    grounded, out_of_scope, statuses = [], [], set()
    for response in payload["responses"]:
        if response.get("status") == "failed":
            raise ValueError("live artifact contains failed rows; it is not a complete paired run")
        question = questions_by_id[response["id"]]
        statuses.add(response.get("post_processing_status"))
        anchors = [hit["source_page_anchor_id"] for hit in response.get("retrieval_hits") or []]
        expected = set(question.get("source_page_anchor_ids") or [])
        if expected:
            rank = next((position for position, anchor in enumerate(anchors, start=1) if anchor in expected), None)
            grounded.append({"question_id": response["id"], "split": question["split"], "evidence_rank": rank, "context_size": len(anchors)})
        elif question.get("question_type") == "out_of_scope":
            out_of_scope.append({"question_id": response["id"], "refused": not anchors, "sources_returned": len(anchors)})
    grounded.sort(key=lambda row: row["question_id"])
    return {"post_processing_status": sorted(status for status in statuses if status), "grounded": grounded, "out_of_scope": out_of_scope}


def summarize_ranks(rows: Sequence[dict]) -> dict:
    n = len(rows)
    hit1 = sum(r["evidence_rank"] == 1 for r in rows)
    found = sum(r["evidence_rank"] is not None for r in rows)
    rr = [reciprocal(r["evidence_rank"]) for r in rows]
    return {"n": n, "recall_at_1": hit1 / n, "recall_at_1_wilson95": wilson_interval(hit1, n),
            "context_recall": found / n, "context_recall_wilson95": wilson_interval(found, n),
            "mrr": sum(rr) / n, "mrr_bootstrap95": bootstrap_mean_interval(rr),
            "mean_context_size": sum(r["context_size"] for r in rows) / n}


def live_evidence(questions_by_id: dict) -> dict:
    """Paired re-analysis of the paid live runs; reads files only."""
    loaded: dict[str, dict] = {}
    def load(name: str) -> dict:
        if name not in loaded:
            loaded[name] = live_artifact_rows(LIVE_DIR / name, questions_by_id)
        return loaded[name]
    pairs = []
    for label, baseline_name, candidate_name in LIVE_PAIRS:
        baseline, candidate = load(baseline_name), load(candidate_name)
        pairs.append({
            "label": label, "baseline": baseline_name, "candidate": candidate_name,
            "baseline_post_processing": baseline["post_processing_status"],
            "candidate_post_processing": candidate["post_processing_status"],
            "baseline_metrics": summarize_ranks(baseline["grounded"]),
            "candidate_metrics": summarize_ranks(candidate["grounded"]),
            "baseline_out_of_scope": baseline["out_of_scope"], "candidate_out_of_scope": candidate["out_of_scope"],
            "paired": paired_comparison(baseline["grounded"], candidate["grounded"]),
        })
    held_out = load(LIVE_ADOPTED_HELD_OUT)
    return {
        "relevance_rule": "first prompt source whose page anchor is a gold anchor (ophthalmology_metrics.py)",
        "pairs": pairs,
        "adopted_held_out": {"metrics": summarize_ranks(held_out["grounded"]), "post_processing": held_out["post_processing_status"],
                             "rows": held_out["grounded"], "out_of_scope": held_out["out_of_scope"]},
        "adopted_development_rows": load(LIVE_ADOPTED_DEVELOPMENT)["grounded"],
    }


def replay_live_agreement(replay_rows: Sequence[dict], live_rows: Sequence[dict]) -> dict:
    """How often the cache replay predicts the live rank of the same policy."""
    live = {row["question_id"]: row["evidence_rank"] for row in live_rows}
    shared = [row for row in replay_rows if row["question_id"] in live]
    return {
        "questions": len(shared),
        "same_rank": sum(row["evidence_rank"] == live[row["question_id"]] for row in shared),
        "same_top1_outcome": sum((row["evidence_rank"] == 1) == (live[row["question_id"]] == 1) for row in shared),
        "differences": [{"question_id": row["question_id"], "replay_rank": row["evidence_rank"], "live_rank": live[row["question_id"]]}
                        for row in shared if row["evidence_rank"] != live[row["question_id"]]],
    }


def lever_grid() -> list[tuple[str, LeverConfig]]:
    """(family, config) pairs. ``adopted`` is the comparison baseline for all."""
    adopted = LeverConfig(name="adopted")
    grid: list[tuple[str, LeverConfig]] = [("baseline", adopted)]
    no_rerank = dict(rerank_candidates=0)
    grid.append(("retrieval_without_rerank", replace(adopted, name="dense_no_rerank", **no_rerank)))
    grid.append(("retrieval_without_rerank", replace(adopted, name="dense_no_rerank_no_cutoff", dense_min_score=None, **no_rerank)))
    grid.append(("retrieval_without_rerank", replace(adopted, name="sparse_no_rerank", retrieval="sparse", dense_min_score=None, **no_rerank)))
    for k in (1, 2, 5, 10, 30, 60):
        grid.append(("rrf_k_without_rerank", replace(adopted, name=f"hybrid_k{k}_no_rerank", retrieval="hybrid", rrf_k=k, dense_min_score=None, **no_rerank)))
    for k in (1, 2, 60):
        grid.append(("rrf_k_with_rerank", replace(adopted, name=f"hybrid_k{k}_rerank", retrieval="hybrid", rrf_k=k, dense_min_score=None)))
    for window in (1, 2, 3, 4, 5, 6, 7, 8):
        grid.append(("rerank_window", replace(adopted, name=f"rerank_candidates_{window}", rerank_candidates=window, rerank_keep=min(5, window))))
        grid.append(("rerank_window_hybrid", replace(adopted, name=f"hybrid_k2_rerank_candidates_{window}", retrieval="hybrid", dense_min_score=None,
                                                     rerank_candidates=window, rerank_keep=min(5, window))))
    for keep in (1, 2, 3, 4, 6, 8):
        grid.append(("rerank_keep", replace(adopted, name=f"rerank_keep_{keep}", rerank_keep=keep)))
    for cutoff in (None, 0.30, 0.35, 0.40, 0.45, 0.50):
        grid.append(("dense_cutoff", replace(adopted, name=f"dense_min_score_{cutoff}", dense_min_score=cutoff)))
    for threshold in (0.001, 0.01, 0.05, 0.1, 0.2, 0.3, 0.5):
        grid.append(("rerank_threshold", replace(adopted, name=f"rerank_min_relevance_{threshold}", rerank_min_relevance=threshold)))
    for seeds, per_seed in ((1, 1), (1, 2), (4, 2)):
        grid.append(("neighbours", replace(adopted, name=f"neighbours_{seeds}x{per_seed}", neighbor_seeds=seeds, neighbors_per_seed=per_seed)))
    for per_page in (1, 2):
        grid.append(("diversity", replace(adopted, name=f"diversity_{per_page}_per_page", diversity_max_per_page=per_page)))
    for budget in (4_000, 12_000, 16_000):
        grid.append(("context_budget", replace(adopted, name=f"context_bytes_{budget}", max_context_bytes=budget)))
    grid.append(("source_filter", replace(adopted, name="oracle_gold_source_selection", source_filter="gold_source")))
    for per_version in (4, 8, 20):
        grid.append(("semantic_chunking", replace(adopted, name=f"semantic_256_0.45_per_version_{per_version}", corpus="semantic_256_0.45", per_version_limit=per_version)))
    grid.append(("semantic_chunking", replace(adopted, name="semantic_256_0.45_no_cutoff", corpus="semantic_256_0.45", per_version_limit=20, dense_min_score=None)))
    for combo_seeds, combo_budget in product((0, 4), (8_000, 16_000)):
        if combo_seeds or combo_budget != 8_000:
            grid.append(("combination", replace(adopted, name=f"neighbours_{combo_seeds}x2_bytes_{combo_budget}", neighbor_seeds=combo_seeds,
                                                 neighbors_per_seed=2 if combo_seeds else 0, max_context_bytes=combo_budget)))
    return grid


def run(*, questions: Sequence[dict], bge: CachedBGE, rerank_cache: dict) -> dict:
    corpora = {name: load_corpus(name) for name in CORPORA}
    scores = {name: load_question_scores(chunks, questions, bge, rerank_cache) for name, chunks in corpora.items()}
    grid = lever_grid()
    rows = {config.name: [simulate(config, q, corpora[config.corpus]) for q in scores[config.corpus]] for _family, config in grid}
    baseline = rows["adopted"]
    comparisons = {config.name: paired_comparison(baseline, rows[config.name]) for _family, config in grid if config.name != "adopted"}
    names = list(comparisons)
    for metric, getter in (("mrr", lambda c: c["mrr_sign_flip_p"]), ("recall_at_1", lambda c: c["recall_at_1"]["exact_mcnemar_p"]),
                           ("context_recall", lambda c: c["context_recall"]["exact_mcnemar_p"])):
        for name, adjusted in zip(names, holm_adjust([getter(comparisons[n]) for n in names])):
            comparisons[name][f"{metric}_holm_p"] = adjusted
    configs = []
    for family, config in grid:
        record = {"family": family, "config": asdict(config), "all": summarize(rows[config.name])}
        for split in ("development", "held_out"):
            subset = [r for r in rows[config.name] if r["split"] == split]
            record[split] = summarize(subset)
        record["questions"] = rows[config.name]
        if config.name != "adopted":
            record["paired_vs_adopted"] = comparisons[config.name]
        configs.append(record)
    return {
        "chance": {name: chance_baseline([len(q.gold) for q in scores[name]], len(corpora[name])) for name in corpora},
        "corpora": {name: {"chunks": len(chunks), "per_source": {s: sum(c.source == s for c in chunks) for s in sorted({c.source for c in chunks})},
                           "utf8_bytes": [len(c.text.strip().encode()) for c in chunks]} for name, chunks in corpora.items()},
        "gold_chunks_per_question": {name: {q.question_id: sorted(q.gold) for q in scores[name]} for name in corpora},
        "separability": {name: separability(scores[name], corpora[name]) for name in corpora},
        "minimum_one_directional_discordant_for_p_lt_0_05": minimum_discordant_for_significance(),
        "configs": configs,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, help="new report name under .cache/semantic-chunking; never overwritten")
    args = parser.parse_args()
    out = CACHE / args.output
    if Path(args.output).name != args.output or out.exists():
        raise ValueError("evidence output must be a new bare file name; existing evidence is never overwritten")
    questions = [q for q in json.loads((ROOT / "test/evaluation/ophthalmology_questions.v1.json").read_text())["questions"]
                 if q["gold_evidence"].get("source_page_anchor_id")]
    bge = CachedBGE()
    rerank_cache = json.loads((CACHE / "rerank-cache.json").read_text())
    result = run(questions=questions, bge=bge, rerank_cache=rerank_cache)
    all_questions = {q["id"]: q for q in json.loads((ROOT / "test/evaluation/ophthalmology_questions.v1.json").read_text())["questions"]}
    live = live_evidence(all_questions)
    adopted_rows = next(record["questions"] for record in result["configs"] if record["config"]["name"] == "adopted")
    live["replay_vs_live_adopted"] = replay_live_agreement(adopted_rows, [*live["adopted_development_rows"], *live["adopted_held_out"]["rows"]])
    result["live_artifacts"] = live
    report = {
        "format": "retrieval-lever-offline-replay-v1",
        "scope": "cache-only retrieval replay plus re-reading of already-paid live artifacts; no embedding, reranker, LLM, Qdrant, SQL or Raven call",
        "query_mode": "historical_raw",
        "query_construction_parity": False,
        "evaluation_status": "exploratory_all_splits_previously_exposed",
        "reranker_cache_provenance": "legacy_unbound_reranker_revision",
        "model_requests": bge.calls,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "seed": SEED,
        "eligible_questions": len(questions),
        **result,
    }
    with out.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    for record in result["configs"]:
        metrics = record["all"]
        paired = record.get("paired_vs_adopted", {})
        print(json.dumps({"name": record["config"]["name"], "mrr": round(metrics["mrr"], 4), "r1": round(metrics["recall_at_1"], 4),
                          "ctx": round(metrics["context_recall"], 4), "size": round(metrics["mean_context_size"], 2),
                          "dMRR": round(paired.get("mrr_difference", 0.0), 4), "p": round(paired.get("mrr_sign_flip_p", 1.0), 4)}), flush=True)
    print("Saved:", out, flush=True)


if __name__ == "__main__":
    main()
