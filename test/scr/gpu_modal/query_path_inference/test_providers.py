from __future__ import annotations

import asyncio
from collections import UserDict
import sys
import threading
import types

import numpy as np
import pytest

from scr.gpu_modal.query_path_inference.config import LoadedEmbeddingContract, QueryPathSettings
import scr.gpu_modal.query_path_inference.providers as providers_module
from scr.gpu_modal.query_path_inference.providers import (
    FlagEmbeddingQueryEmbedder,
    FlagEmbeddingQueryReranker,
    HybridParityReceipt,
    HYBRID_PARITY_PROBE_TEXTS,
    QueryAdmissionRejected,
    QueryEmbedding,
    QueryGpuExecutor,
    RerankResult,
    SparseEmbedding,
    build_local_query_providers,
    compare_embedding_vectors,
    load_flag_embedding_models,
)


_REVISION = "a" * 40


def _settings(**values: object) -> QueryPathSettings:
    return QueryPathSettings(index_embedding_revision=_REVISION, **values)


class _EmbedModel:
    def __init__(self, *, dimensions: int = 1024, sparse_weights: list[dict[object, object]] | None = None) -> None:
        self.dimensions = dimensions
        self.sparse_weights = sparse_weights
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
        self.calls.append((texts, kwargs))
        lexical_weights = self.sparse_weights or [{} for _ in texts]
        return {
            "dense_vecs": [[1.0, *([0.0] * (self.dimensions - 1))] for _ in texts],
            "lexical_weights": lexical_weights,
        }


class _RerankerModel:
    def __init__(self, scores: list[float]) -> None:
        self.scores = scores
        self.calls: list[tuple[list[list[str]], object, object]] = []

    def compute_score(self, pairs: list[list[str]], **kwargs: object) -> list[float]:
        self.calls.append((pairs, kwargs["batch_size"], kwargs["max_length"]))
        return self.scores


def test_embedder_uses_exact_index_length_batch_and_dimension_contract() -> None:
    async def scenario() -> None:
        settings = _settings(embedding_batch_size=3)
        executor = QueryGpuExecutor(settings)
        model = _EmbedModel()
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            vectors = await provider.embed_queries(("first", "second"))
        finally:
            await provider.aclose()
            await executor.aclose()
        assert len(vectors) == 2
        assert all(len(vector.dense) == 1024 for vector in vectors)
        assert model.calls == [(["first", "second"], {
            "batch_size": 3,
            "max_length": 8192,
            "return_dense": True,
            "return_sparse": True,
            "return_colbert_vecs": False,
        })]

    asyncio.run(scenario())


def test_embedder_rejects_incompatible_vector_dimension_without_fabricating_a_vector() -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _EmbedModel(dimensions=3), settings=settings, executor=executor, token_counter=len
        )
        try:
            with pytest.raises(RuntimeError, match="incompatible embedding dimension"):
                await provider.embed_queries(("query",))
        finally:
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_embedder_rejects_non_normalized_dense_output_when_index_contract_requires_it() -> None:
    class _UnnormalizedEmbedModel(_EmbedModel):
        def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
            result = super().encode(texts, **kwargs)
            result["dense_vecs"] = [[2.0, *([0.0] * (self.dimensions - 1))] for _ in texts]
            return result

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _UnnormalizedEmbedModel(), settings=settings, executor=executor, token_counter=len
        )
        try:
            with pytest.raises(RuntimeError, match="normalized index vectors"):
                await provider.embed_queries(("query",))
        finally:
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_embedder_rejects_actual_tokenizer_overflow_before_model_can_truncate() -> None:
    async def scenario() -> None:
        settings = _settings(embedding_max_length=8192, index_embedding_max_length=8192)
        executor = QueryGpuExecutor(settings)
        model = _EmbedModel()
        provider = FlagEmbeddingQueryEmbedder(
            model,
            settings=settings,
            executor=executor,
            token_counter=lambda _text: settings.embedding_max_length + 1,
        )
        try:
            with pytest.raises(ValueError, match="embedding_max_length"):
                await provider.embed_queries(("long query",))
            assert model.calls == []
        finally:
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_real_batch_encoding_style_tokenizer_mapping_is_accepted_for_embedding_and_reranking() -> None:
    class _BatchEncodingTokenizer(UserDict[str, list[int]]):
        def __call__(self, *_texts: str, **_kwargs: object) -> "_BatchEncodingTokenizer":
            return self

    class _EmbeddingWithBatchEncoding(_EmbedModel):
        tokenizer = _BatchEncodingTokenizer({"input_ids": [1, 2]})

    class _RerankerWithBatchEncoding(_RerankerModel):
        tokenizer = _BatchEncodingTokenizer({"input_ids": [1, 2, 3]})

        def __init__(self) -> None:
            super().__init__([0.5])

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        embedder = FlagEmbeddingQueryEmbedder(
            _EmbeddingWithBatchEncoding(), settings=settings, executor=executor,
            token_counter=lambda value: providers_module._token_count(_EmbeddingWithBatchEncoding.tokenizer, value),
        )
        reranker = FlagEmbeddingQueryReranker(
            _RerankerWithBatchEncoding(), settings=settings, executor=executor,
            pair_token_counter=lambda query, document: providers_module._token_count(
                _RerankerWithBatchEncoding.tokenizer, query, document,
            ),
        )
        try:
            assert await embedder.embed_queries(("query",))
            assert await reranker.score_all("query", ("document",)) == (RerankResult(index=0, score=0.5),)
        finally:
            await embedder.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_reranker_accepts_numpy_score_arrays_and_scalars_in_original_order() -> None:
    class _NumpyReranker(_RerankerModel):
        def __init__(self, value: object) -> None:
            super().__init__([])
            self.value = value

        def compute_score(self, pairs: list[list[str]], **kwargs: object) -> object:
            self.calls.append((pairs, kwargs["batch_size"], kwargs["max_length"]))
            return self.value

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        array_provider = FlagEmbeddingQueryReranker(
            _NumpyReranker(np.array([np.float32(0.1), np.float32(0.9)])),
            settings=settings, executor=executor, pair_token_counter=lambda *_: 1,
        )
        scalar_provider = FlagEmbeddingQueryReranker(
            _NumpyReranker(np.array(np.float32(0.25))),
            settings=settings, executor=executor, pair_token_counter=lambda *_: 1,
        )
        try:
            assert await array_provider.score_all("q", ("one", "two")) == (
                RerankResult(index=0, score=pytest.approx(0.1)),
                RerankResult(index=1, score=pytest.approx(0.9)),
            )
            assert await scalar_provider.score_all("q", ("only",)) == (RerankResult(index=0, score=pytest.approx(0.25)),)
        finally:
            await executor.aclose()

    asyncio.run(scenario())


def test_embedder_returns_dense_and_sparse_vectors_from_one_bge_call() -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = _EmbedModel(sparse_weights=[{"3": 0.5, 1: 0.2}])
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            result = await provider.embed_queries(("query",))
            dense_only = await provider.embed_dense_queries(("query",))
        finally:
            await provider.aclose()
            await executor.aclose()
        assert result == (
            QueryEmbedding(
                dense=(1.0, *([0.0] * 1023)),
                sparse=SparseEmbedding(indices=(1, 3), values=(0.2, 0.5)),
            ),
        )
        assert dense_only == (result[0].dense,)
        assert len(model.calls) == 2

    asyncio.run(scenario())


def test_embedder_accepts_flag_embedding_numpy_scalars_like_the_existing_hybrid_contract() -> None:
    class _NumpyEmbedModel(_EmbedModel):
        def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
            result = super().encode(texts, **kwargs)
            result["dense_vecs"] = [[np.float32(1.0), *([np.float32(0.0)] * (self.dimensions - 1))] for _ in texts]
            result["lexical_weights"] = [{np.int64(7): np.float32(0.25)} for _ in texts]
            return result

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _NumpyEmbedModel(), settings=settings, executor=executor, token_counter=len
        )
        try:
            result = await provider.embed_queries(("query",))
        finally:
            await provider.aclose()
            await executor.aclose()
        assert result[0].sparse == SparseEmbedding(indices=(7,), values=(0.25,))

    asyncio.run(scenario())


class _NonDefaultNormalizationProbeModel(_EmbedModel):
    """Built without FlagEmbedding's default: the ``__init__`` default is False."""

    def __init__(self, normalize_embeddings: bool = False) -> None:
        super().__init__()
        self.normalize_embeddings = normalize_embeddings


class _DefaultNormalizationProbeModel(_EmbedModel):
    """Keeps the pinned default (True) in its signature, so the instance decides."""

    def __init__(self, normalize_embeddings: bool = True) -> None:
        super().__init__()
        self.normalize_embeddings = normalize_embeddings


@pytest.mark.parametrize(
    ("build_model", "refusal"),
    [
        pytest.param(
            _NonDefaultNormalizationProbeModel,
            "default normalization is incompatible",
            id="signature-default-not-normalized",
        ),
        pytest.param(
            lambda: _DefaultNormalizationProbeModel(normalize_embeddings=False),
            "not normalized",
            id="default-kept-but-instance-not-normalized",
        ),
    ],
)
def test_same_model_hybrid_parity_rejects_a_nondefault_or_non_normalized_model(
    monkeypatch: pytest.MonkeyPatch,
    build_model: object,
    refusal: str,
) -> None:
    """``/internal/hybrid-parity`` refuses before encoding on a non-default model.

    ``measure_existing_hybrid_parity`` is the live caller of the pinned
    default-normalization check. Both of its refusals are pinned: a model class
    whose ``normalize_embeddings`` default is not True, and a model that keeps
    the default in its signature but was loaded with ``normalize_embeddings=False``.
    Either must be refused, never measured.
    """

    monkeypatch.setattr(providers_module.importlib.metadata, "version", lambda _name: "1.4.2")

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = build_model()
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            with pytest.raises(RuntimeError, match=refusal):
                await provider.measure_existing_hybrid_parity(HYBRID_PARITY_PROBE_TEXTS)
        finally:
            await provider.aclose()
            await executor.aclose()
        assert model.calls == []

    asyncio.run(scenario())


def test_same_loaded_model_hybrid_parity_reports_measured_dense_and_sparse_agreement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ProbeEmbedModel(_EmbedModel):
        def __init__(self, normalize_embeddings: bool = True) -> None:
            super().__init__(sparse_weights=[{"4": 0.75}, {"5": 0.25}, {}])
            self.normalize_embeddings = normalize_embeddings

    monkeypatch.setattr(providers_module.importlib.metadata, "version", lambda _name: "1.4.2")

    async def scenario() -> None:
        settings = _settings(embedding_batch_size=8)
        executor = QueryGpuExecutor(settings)
        model = _ProbeEmbedModel()
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            receipt = await provider.measure_existing_hybrid_parity(HYBRID_PARITY_PROBE_TEXTS)
        finally:
            await provider.aclose()
            await executor.aclose()
        assert receipt == HybridParityReceipt(
            flag_embedding_version="1.4.2",
            normalize_embeddings=True,
            probe_count=3,
            dense_cosine=1.0,
            dense_max_abs_difference=0.0,
            sparse_token_ids_exact=True,
            sparse_values_exact=True,
        )
        assert model.calls == [
            (list(HYBRID_PARITY_PROBE_TEXTS), {
                "batch_size": 3, "max_length": 8192, "return_dense": True, "return_sparse": True, "return_colbert_vecs": False,
            }),
            (list(HYBRID_PARITY_PROBE_TEXTS), {
                "batch_size": 8, "max_length": 8192, "return_dense": True, "return_sparse": True, "return_colbert_vecs": False,
            }),
        ]
        assert receipt.payload(settings)["profile"] == "bge-m3-hybrid-v1"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "weights",
    [
        [{"01": 0.5}],
        [{True: 0.5}],
        [{"3": float("nan")}],
        [{"3": -0.1}],
    ],
)
def test_embedder_rejects_invalid_sparse_weights_without_coercion(weights: list[dict[object, object]]) -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _EmbedModel(sparse_weights=weights), settings=settings, executor=executor, token_counter=len
        )
        try:
            with pytest.raises(RuntimeError, match="invalid sparse embedding"):
                await provider.embed_queries(("query",))
        finally:
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_reranker_bounds_candidates_and_preserves_original_indexes() -> None:
    async def scenario() -> None:
        settings = _settings(rerank_top_k_in=3, rerank_top_k_out=2, rerank_batch_size=2, rerank_max_length=777)
        executor = QueryGpuExecutor(settings)
        model = _RerankerModel([0.1, 0.9, 0.4])
        provider = FlagEmbeddingQueryReranker(
            model, settings=settings, executor=executor, pair_token_counter=lambda query, document: len(query) + len(document)
        )
        try:
            all_results = await provider.score_all("query", ("one", "two", "three"))
            results = await provider.rerank("query", ("one", "two", "three"))
            assert all_results == (
                RerankResult(index=0, score=0.1),
                RerankResult(index=1, score=0.9),
                RerankResult(index=2, score=0.4),
            )
            assert results == (RerankResult(index=1, score=0.9), RerankResult(index=2, score=0.4))
            assert model.calls == [
                ([["query", "one"], ["query", "two"], ["query", "three"]], 2, 777),
                ([["query", "one"], ["query", "two"], ["query", "three"]], 2, 777),
            ]
            with pytest.raises(ValueError, match="rerank_top_k_in"):
                await provider.rerank("query", ("one", "two", "three", "four"))
        finally:
            await executor.aclose()

    asyncio.run(scenario())


def test_queue_admission_rejects_before_unbounded_work_accumulates() -> None:
    started = threading.Event()
    unblock = threading.Event()

    class _BlockingEmbedModel(_EmbedModel):
        def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
            started.set()
            unblock.wait()
            return super().encode(texts, **kwargs)

    async def scenario() -> None:
        settings = _settings(gpu_semaphore=1, thread_pool_size=1, max_queue_depth=0)
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _BlockingEmbedModel(), settings=settings, executor=executor, token_counter=len
        )
        running = asyncio.create_task(provider.embed_queries(("first",)))
        try:
            await asyncio.to_thread(started.wait)
            with pytest.raises(QueryAdmissionRejected, match="queue is full"):
                await provider.embed_queries(("second",))
            unblock.set()
            await running
        finally:
            unblock.set()
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_repeated_cancellation_keeps_the_gpu_slot_until_thread_work_finishes() -> None:
    started = threading.Event()
    unblock = threading.Event()

    class _BlockingEmbedModel(_EmbedModel):
        def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
            started.set()
            unblock.wait()
            return super().encode(texts, **kwargs)

    async def scenario() -> None:
        settings = _settings(gpu_semaphore=1, thread_pool_size=1, max_queue_depth=0)
        executor = QueryGpuExecutor(settings)
        provider = FlagEmbeddingQueryEmbedder(
            _BlockingEmbedModel(), settings=settings, executor=executor, token_counter=len
        )
        running = asyncio.create_task(provider.embed_queries(("first",)))
        try:
            await asyncio.to_thread(started.wait)
            running.cancel()
            await asyncio.sleep(0)
            running.cancel()
            await asyncio.sleep(0)
            # The caller is gone, but its queue position is held until the
            # model call on the lane thread has really finished.
            with pytest.raises(QueryAdmissionRejected):
                await provider.embed_queries(("second",))
            unblock.set()
            with pytest.raises(asyncio.CancelledError):
                await running
            while executor.occupancy().reservations_held:
                await asyncio.sleep(0.001)
            assert await provider.embed_queries(("third",))
        finally:
            unblock.set()
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


class _GatedEmbedModel(_EmbedModel):
    """Blocks its first encode until released, recording the thread of every call."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.threads: set[int] = set()

    def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
        self.threads.add(threading.get_ident())
        if not self.started.is_set():
            self.started.set()
            self.release.wait()
        return super().encode(texts, **kwargs)


async def _queued(task_count: int) -> None:
    for _ in range(task_count):
        await asyncio.sleep(0)


def test_embedding_lane_coalesces_requests_queued_while_the_model_is_busy() -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = _GatedEmbedModel()
        counted: set[int] = set()

        def token_counter(text: str) -> int:
            counted.add(threading.get_ident())
            return len(text)

        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=token_counter)
        try:
            first = asyncio.create_task(provider.embed_queries(("first",)))
            await asyncio.to_thread(model.started.wait)
            rest = [asyncio.create_task(provider.embed_queries((f"q{i}", f"r{i}"))) for i in range(3)]
            await _queued(5)
            model.release.set()
            results = await asyncio.gather(first, *rest)
        finally:
            model.release.set()
            await provider.aclose()
            await executor.aclose()
        assert [texts for texts, _ in model.calls] == [["first"], ["q0", "r0", "q1", "r1", "q2", "r2"]]
        assert [len(result) for result in results] == [1, 2, 2, 2]
        # The tokenizer and the model only ever ran on the lane's one thread.
        assert len(model.threads) == 1 and counted == model.threads

    asyncio.run(scenario())


def test_embedding_lane_call_never_exceeds_its_text_cap() -> None:
    async def scenario() -> None:
        settings = _settings(embedding_lane_max_texts=3)
        executor = QueryGpuExecutor(settings)
        model = _GatedEmbedModel()
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            first = asyncio.create_task(provider.embed_queries(("first",)))
            await asyncio.to_thread(model.started.wait)
            rest = [asyncio.create_task(provider.embed_queries((f"a{i}", f"b{i}"))) for i in range(3)]
            await _queued(5)
            model.release.set()
            await asyncio.gather(first, *rest)
        finally:
            model.release.set()
            await provider.aclose()
            await executor.aclose()
        assert [len(texts) for texts, _ in model.calls] == [1, 2, 2, 2]

    asyncio.run(scenario())


def test_embedding_lane_fails_only_the_request_that_is_too_long() -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = _GatedEmbedModel()
        provider = FlagEmbeddingQueryEmbedder(
            model, settings=settings, executor=executor,
            token_counter=lambda text: settings.embedding_max_length + 1 if text == "long" else 1,
        )
        try:
            first = asyncio.create_task(provider.embed_queries(("first",)))
            await asyncio.to_thread(model.started.wait)
            good = asyncio.create_task(provider.embed_queries(("good",)))
            bad = asyncio.create_task(provider.embed_queries(("long",)))
            await _queued(5)
            model.release.set()
            await first
            assert len(await good) == 1
            with pytest.raises(ValueError, match="embedding_max_length"):
                await bad
        finally:
            model.release.set()
            await provider.aclose()
            await executor.aclose()
        assert [texts for texts, _ in model.calls] == [["first"], ["good"]]

    asyncio.run(scenario())


def test_a_failed_lane_call_fails_every_request_in_it_and_the_lane_keeps_serving() -> None:
    class _FlakyEmbedModel(_GatedEmbedModel):
        def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]:
            if texts == ["x", "y"]:
                raise RuntimeError("CUDA error: device-side assert")
            return super().encode(texts, **kwargs)

    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = _FlakyEmbedModel()
        provider = FlagEmbeddingQueryEmbedder(model, settings=settings, executor=executor, token_counter=len)
        try:
            first = asyncio.create_task(provider.embed_queries(("first",)))
            await asyncio.to_thread(model.started.wait)
            x = asyncio.create_task(provider.embed_queries(("x",)))
            y = asyncio.create_task(provider.embed_queries(("y",)))
            await _queued(5)
            model.release.set()
            await first
            for task in (x, y):
                with pytest.raises(RuntimeError, match="CUDA"):
                    await task
            assert len(await provider.embed_queries(("after",))) == 1
            assert executor.occupancy().reservations_held == 0
        finally:
            model.release.set()
            await provider.aclose()
            await executor.aclose()

    asyncio.run(scenario())


def test_three_hundred_simultaneous_requests_are_all_answered_in_few_model_calls() -> None:
    async def scenario() -> None:
        settings = _settings(max_queue_depth=400)
        executor = QueryGpuExecutor(settings)
        embed_model = _GatedEmbedModel()
        embed_model.started.set()  # no gate: plain concurrent load
        rerank_model = _ScoringRerankerModel()
        embedder = FlagEmbeddingQueryEmbedder(embed_model, settings=settings, executor=executor, token_counter=len)
        reranker = FlagEmbeddingQueryReranker(
            rerank_model, settings=settings, executor=executor, pair_token_counter=lambda q, d: len(q) + len(d)
        )
        try:
            embeddings, rankings = await asyncio.gather(
                asyncio.gather(*(embedder.embed_queries((f"question {i}",)) for i in range(300))),
                asyncio.gather(*(reranker.score_all(f"q{i}", [f"d{i}-{j}" for j in range(20)]) for i in range(300))),
            )
        finally:
            await embedder.aclose()
            await reranker.aclose()
            await executor.aclose()
        assert len(embeddings) == 300 and all(len(item) == 1 for item in embeddings)
        assert len(embed_model.calls) <= 4
        assert all(len(texts) <= settings.embedding_lane_max_texts for texts, _ in embed_model.calls)
        # Every request got its own 20 scores, in its own candidate order.
        assert [[result.index for result in ranking] for ranking in rankings] == [list(range(20))] * 300
        assert [ranking[0].score for ranking in rankings] == [float(i) for i in range(300)]
        assert len(rerank_model.calls) <= 300 * 20 // settings.rerank_lane_max_pairs + 4
        assert all(len(pairs) <= settings.rerank_lane_max_pairs for pairs, _, _ in rerank_model.calls)

    asyncio.run(scenario())


class _ScoringRerankerModel:
    """Scores a pair by the request number in its query (``q<i>``) to prove routing."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[list[str]], object, object]] = []

    def compute_score(self, pairs: list[list[str]], **kwargs: object) -> list[float]:
        self.calls.append((pairs, kwargs["batch_size"], kwargs["max_length"]))
        return [float(query[1:]) for query, _ in pairs]


def test_rerank_lane_fails_only_the_request_with_an_oversized_pair() -> None:
    async def scenario() -> None:
        settings = _settings()
        executor = QueryGpuExecutor(settings)
        model = _ScoringRerankerModel()
        reranker = FlagEmbeddingQueryReranker(
            model, settings=settings, executor=executor,
            pair_token_counter=lambda q, d: settings.rerank_max_length + 1 if d == "huge" else 1,
        )
        try:
            good, bad = await asyncio.gather(
                reranker.score_all("q1", ["a", "b"]),
                reranker.score_all("q2", ["huge"]),
                return_exceptions=True,
            )
        finally:
            await reranker.aclose()
            await executor.aclose()
        assert [result.index for result in good] == [0, 1]
        assert isinstance(bad, ValueError) and "rerank_max_length" in str(bad)

    asyncio.run(scenario())


def test_factory_requires_verified_immutable_index_contract_before_loading_flag_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings()
    contract = LoadedEmbeddingContract(
        repository="BAAI/bge-m3",
        revision=_REVISION,
        dimensions=1024,
        max_length=8192,
        l2_normalized=True,
    )
    created: dict[str, object] = {}
    module = types.ModuleType("FlagEmbedding")
    module.BGEM3FlagModel = lambda *args, **kwargs: created.setdefault("embedder", (args, kwargs))
    module.FlagReranker = lambda *args, **kwargs: created.setdefault("reranker", (args, kwargs))
    monkeypatch.setitem(sys.modules, "FlagEmbedding", module)

    embedder, reranker = load_flag_embedding_models(
        embedding_model_path="/read-only/bge",
        reranker_model_path="/read-only/reranker",
        embedding_contract=contract,
        settings=settings,
    )

    assert embedder == created["embedder"]
    assert reranker == created["reranker"]
    assert created["embedder"] == (("/read-only/bge",), {
        "use_fp16": True,
        "normalize_embeddings": True,
        "devices": "cuda:0",
    })
    with pytest.raises(RuntimeError, match="does not match"):
        load_flag_embedding_models(
            embedding_model_path="/read-only/bge",
            reranker_model_path="/read-only/reranker",
            embedding_contract=LoadedEmbeddingContract(
                repository="BAAI/bge-m3",
                revision="b" * 40,
                dimensions=1024,
                max_length=8192,
                l2_normalized=True,
            ),
            settings=settings,
        )


def test_embedding_parity_report_exposes_float_difference_without_declaring_equivalence() -> None:
    report = compare_embedding_vectors((1.0, 0.0), (0.9, 0.1))

    assert report.dimensions == 2
    assert report.cosine_similarity < 1.0
    assert report.max_absolute_difference == pytest.approx(0.1)


def test_coload_builder_uses_the_models_real_tokenizers_for_preinference_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Tokenizer:
        def __call__(self, *texts: str, **_kwargs: object) -> dict[str, object]:
            return {"input_ids": list(range(sum(len(text) for text in texts)))}

    class _FactoryEmbed(_EmbedModel):
        tokenizer = _Tokenizer()

    class _FactoryReranker(_RerankerModel):
        tokenizer = _Tokenizer()

        def __init__(self) -> None:
            super().__init__([0.25])

    module = types.ModuleType("FlagEmbedding")
    module.BGEM3FlagModel = lambda *_args, **_kwargs: _FactoryEmbed()
    module.FlagReranker = lambda *_args, **_kwargs: _FactoryReranker()
    monkeypatch.setitem(sys.modules, "FlagEmbedding", module)
    settings = _settings()
    contract = LoadedEmbeddingContract("BAAI/bge-m3", _REVISION, 1024, 8192, True)

    async def scenario() -> None:
        embedder, reranker, executor = build_local_query_providers(
            embedding_model_path="/read-only/bge",
            reranker_model_path="/read-only/reranker",
            embedding_contract=contract,
            settings=settings,
        )
        try:
            assert await embedder.embed_queries(("query",))
            assert await reranker.rerank("q", ("document",)) == (RerankResult(index=0, score=0.25),)
        finally:
            await embedder.aclose()
            await executor.aclose()

    asyncio.run(scenario())
