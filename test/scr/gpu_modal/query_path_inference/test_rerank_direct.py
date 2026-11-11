"""The one-pass rerank scorer keeps every request's scores and errors (plan 2026-11-11, wave 1A).

The GPU forward pass is replaced by a deterministic fake; what is tested here is
the part that must equal FlagEmbedding's behaviour: one tokenization per pair,
the length check from that one pass, longest-first batching, results in input
order, and the start-up parity guard that keeps the old scorer on any doubt.
"""
from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.providers import FlagEmbeddingQueryReranker, QueryGpuExecutor
from scr.gpu_modal.query_path_inference.rerank_direct import DirectPairScorer, EncodedPairs, parity_check


class FakeTokenizer:
    """One token per word, plus 4 special tokens for a pair (like <s> q </s></s> p </s>)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, text, text_pair, **kwargs):
        self.calls += 1
        assert kwargs["truncation"] is False and kwargs["padding"] is False
        ids = [[0] + [len(w) for w in q.split()] + [2, 2] + [len(w) for w in p.split()] + [2]
               for q, p in zip(text, text_pair)]
        return {"input_ids": ids, "attention_mask": [[1] * len(i) for i in ids]}

    def pad(self, encoded, **kwargs):
        raise AssertionError("not used with an injected forward")


def _score(ids: list[int]) -> float:
    return sum(ids) / 100.0


def _forward(encoded: EncodedPairs, batch: list[int]) -> list[float]:
    return [_score(encoded.input_ids[i]) for i in batch]


def _scorer(batch_size: int = 2, max_length: int = 64) -> tuple[DirectPairScorer, FakeTokenizer]:
    tokenizer = FakeTokenizer()
    return DirectPairScorer(model=object(), tokenizer=tokenizer, batch_size=batch_size, max_length=max_length), tokenizer


def test_scores_come_back_in_input_order_from_longest_first_batches() -> None:
    scorer, tokenizer = _scorer(batch_size=2)
    pairs = [["q", "a b"], ["q", "a b c d e"], ["q", "a"], ["q", "a b c"]]
    encoded = scorer.encode(pairs)
    assert tokenizer.calls == 1                                     # one tokenization for all pairs
    assert scorer.batches(encoded) == [[1, 3], [0, 2]]              # longest first
    assert scorer.score_encoded(encoded, forward=_forward) == [_score(ids) for ids in encoded.input_ids]


def test_a_non_finite_score_is_refused() -> None:
    scorer, _ = _scorer()
    encoded = scorer.encode([["q", "a"]])
    with pytest.raises(RuntimeError):
        scorer.score_encoded(encoded, forward=lambda e, b: [math.nan for _ in b])


def test_parity_passes_within_the_bound_and_fails_beyond_it() -> None:
    scorer, _ = _scorer()
    scorer._forward = _forward  # type: ignore[method-assign]

    def reference(pairs):
        return [_score(ids) for ids in scorer.encode(pairs).input_ids]

    assert parity_check(direct=scorer, reference=reference, max_delta=1e-3).passed
    shifted = parity_check(direct=scorer, reference=lambda p: [v + 0.01 for v in reference(p)], max_delta=1e-3)
    assert not shifted.passed and shifted.reason == "delta_too_large"
    broken = parity_check(direct=scorer, reference=lambda p: 1 / 0, max_delta=1e-3)
    assert not broken.passed and broken.reason == "error_zerodivisionerror"


def _reranker(max_length: int) -> tuple[FlagEmbeddingQueryReranker, DirectPairScorer]:
    settings = QueryPathSettings(rerank_max_length=max_length, rerank_scorer="direct")
    scorer, _ = _scorer(batch_size=3, max_length=max_length)
    scorer._forward = _forward  # type: ignore[method-assign]
    reranker = FlagEmbeddingQueryReranker(
        SimpleNamespace(compute_score=lambda *a, **k: pytest.fail("the old scorer must not run")),
        settings=settings, executor=QueryGpuExecutor(settings),
        pair_token_counter=lambda q, d: pytest.fail("pairs must not be tokenized twice"),
        direct_scorer=scorer,
    )
    return reranker, scorer


def test_grouped_requests_keep_their_own_scores_and_a_long_pair_fails_only_its_request() -> None:
    reranker, scorer = _reranker(max_length=8)
    long_doc = "w " * 20
    outcomes = reranker._score_requests([("q1", ("a b", "c")), ("q2", (long_doc,)), ("q3", ("d e f",))])
    assert isinstance(outcomes[1], ValueError)
    first, third = outcomes[0], outcomes[2]
    expected_first = [_score(ids) for ids in scorer.encode([["q1", "a b"], ["q1", "c"]]).input_ids]
    assert [r.score for r in first] == expected_first and [r.index for r in first] == [0, 1]
    assert [r.score for r in third] == [_score(scorer.encode([["q3", "d e f"]]).input_ids[0])]


def test_the_default_setting_keeps_the_old_scorer() -> None:
    assert QueryPathSettings().rerank_scorer == "flag"
