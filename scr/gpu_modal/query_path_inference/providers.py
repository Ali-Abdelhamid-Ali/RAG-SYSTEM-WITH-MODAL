"""Local, query-only FlagEmbedding providers with bounded GPU admission.

The classes here deliberately know nothing about Modal deployment, HTTP,
Qdrant, indexing, or collection creation.  A runtime can move either provider
to another GPU by substituting the two small protocols below.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
import importlib.metadata
import inspect
import math
from numbers import Integral, Real
from typing import Protocol, TypeVar

from .config import LoadedEmbeddingContract, QueryPathSettings

_T = TypeVar("_T")

# Public, synthetic-only probe inputs.  They exercise English, Arabic, and
# punctuation tokenization without recording a student question or corpus text.
HYBRID_PARITY_PROBE_TEXTS: tuple[str, ...] = (
    "What is the retina?",
    "ما وظيفة الشبكية؟",
    "Eye (20/20): punctuation test!",
)


class FlagEmbeddingEncodeModel(Protocol):
    """Subset of ``BGEM3FlagModel`` used by the query path."""

    def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]: ...


class FlagEmbeddingRerankerModel(Protocol):
    """Subset of ``FlagReranker`` used by the query path."""

    def compute_score(self, pairs: list[list[str]], **kwargs: object) -> float | list[float]: ...


class FlagEmbeddingTokenizer(Protocol):
    """Tokenizer subset used to reject oversized input before model truncation."""

    def __call__(self, *texts: str, add_special_tokens: bool, truncation: bool) -> dict[str, object]: ...


class LocalQueryEmbedder(Protocol):
    """Replaceable asynchronous query-embedding boundary."""

    async def embed_queries(self, texts: Sequence[str]) -> tuple["QueryEmbedding", ...]: ...

    async def embed_dense_queries(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]: ...


class LocalQueryReranker(Protocol):
    """Replaceable asynchronous query reranking boundary."""

    async def score_all(self, query: str, documents: Sequence[str]) -> tuple["RerankResult", ...]: ...

    async def rerank(self, query: str, documents: Sequence[str]) -> tuple["RerankResult", ...]: ...


class QueryAdmissionRejected(RuntimeError):
    """The bounded local GPU queue is full; the HTTP app maps this to 503."""


@dataclass(frozen=True)
class RerankResult:
    """A reranker score tied to the caller's original candidate index."""

    index: int
    score: float


@dataclass(frozen=True)
class SparseEmbedding:
    """One BGE lexical-weight vector, retained with the dense query vector."""

    indices: tuple[int, ...]
    values: tuple[float, ...]


@dataclass(frozen=True)
class QueryEmbedding:
    """Dense and sparse output from one local BGE-M3 encode call."""

    dense: tuple[float, ...]
    sparse: SparseEmbedding


@dataclass(frozen=True)
class HybridContractObservation:
    """Read-only same-model evidence for the existing hybrid BGE contract."""

    flag_embedding_version: str
    max_length: int
    embedding_count: int
    dense_dimensions: tuple[int, ...]
    dense_l2_norms: tuple[float, ...]
    sparse_term_counts: tuple[int, ...]
    sparse_indices_canonical: bool


@dataclass(frozen=True)
class EmbeddingParityReport:
    """Measured comparison only; it deliberately contains no pass/fail cutoff."""

    dimensions: int
    cosine_similarity: float
    max_absolute_difference: float


@dataclass(frozen=True)
class HybridParityReceipt:
    """Measured same-instance compatibility evidence for hybrid query routing.

    It contains only model-contract and numeric comparison data: no probe text,
    vectors, requests, or retrieved content.  Deployment owns where this
    receipt is persisted read-only; a missing or non-matching receipt leaves
    hybrid HTTP routing unavailable.
    """

    flag_embedding_version: str
    normalize_embeddings: bool
    probe_count: int
    dense_cosine: float
    dense_max_abs_difference: float
    sparse_token_ids_exact: bool
    sparse_values_exact: bool

    def payload(self, settings: QueryPathSettings) -> dict[str, object]:
        return {
            "format_version": 1,
            "profile": "bge-m3-hybrid-v1",
            "embedding": {
                "repository": settings.index_embedding_repository,
                "revision": settings.index_embedding_revision,
                "dimensions": settings.index_embedding_dimensions,
                "max_length": settings.index_embedding_max_length,
                "l2_normalized": settings.index_embeddings_l2_normalized,
            },
            "parity": {
                "flag_embedding_version": self.flag_embedding_version,
                "normalize_embeddings": self.normalize_embeddings,
                "probe_count": self.probe_count,
                "dense_cosine": self.dense_cosine,
                "dense_max_abs_difference": self.dense_max_abs_difference,
                "sparse_token_ids_exact": self.sparse_token_ids_exact,
                "sparse_values_exact": self.sparse_values_exact,
            },
        }


class _GpuReservation:
    """One bounded queue position, released only after the worker future ends."""

    def __init__(self, executor: "QueryGpuExecutor", token: object) -> None:
        self._executor = executor
        self._token = token
        self._released = False

    async def run(self, function: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
        async with self._executor._gpu_semaphore:
            loop = asyncio.get_running_loop()
            future: Future[_T] = loop.run_in_executor(
                self._executor._thread_pool,
                partial(function, *args, **kwargs),
            )
            try:
                # Shielding prevents a disconnected request from cancelling the
                # Python future.  Inference itself is non-preemptible, so the
                # GPU slot remains held until actual thread work is complete.
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                # A second cancellation (for example shutdown after a client
                # disconnect) must not release the semaphore while the CUDA
                # call is still executing.  Drain every cancellation until
                # the thread future is terminal, then restore cancellation.
                while not future.done():
                    try:
                        await asyncio.shield(future)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                raise

    def release(self) -> None:
        if not self._released:
            self._executor._queue_tokens.put_nowait(self._token)
            self._released = True


@dataclass(frozen=True)
class GpuExecutorOccupancy:
    """Read-only snapshot of the local FlagEmbedding admission state."""

    semaphore_limit: int
    semaphore_in_use: int
    reservation_capacity: int
    reservations_held: int
    waiting: int
    max_queue_depth: int
    refusals_total: int


class QueryGpuExecutor:
    """Bound synchronous FlagEmbedding work without blocking the event loop.

    Queue capacity includes active work plus ``max_queue_depth`` waiting calls.
    That makes queue overflow explicit instead of allowing a growing task list.
    """

    def __init__(self, settings: QueryPathSettings) -> None:
        self._settings = settings
        self._gpu_semaphore = asyncio.Semaphore(settings.gpu_semaphore)
        self._queue_tokens: asyncio.Queue[object] = asyncio.Queue(
            maxsize=settings.gpu_semaphore + settings.max_queue_depth
        )
        for _ in range(settings.gpu_semaphore + settings.max_queue_depth):
            self._queue_tokens.put_nowait(object())
        self._thread_pool = ThreadPoolExecutor(
            max_workers=settings.thread_pool_size,
            thread_name_prefix="rag-query-gpu",
        )
        self._closed = False
        self._refusals_total = 0

    def occupancy(self) -> GpuExecutorOccupancy:
        """Report slots and queue positions without acquiring or releasing either."""

        limit = self._settings.gpu_semaphore
        capacity = limit + self._settings.max_queue_depth
        in_use = limit - max(0, min(limit, int(getattr(self._gpu_semaphore, "_value", limit))))
        held = max(0, capacity - self._queue_tokens.qsize())
        return GpuExecutorOccupancy(
            semaphore_limit=limit,
            semaphore_in_use=in_use,
            reservation_capacity=capacity,
            reservations_held=held,
            waiting=max(0, held - in_use),
            max_queue_depth=self._settings.max_queue_depth,
            refusals_total=self._refusals_total,
        )

    def reserve(self) -> _GpuReservation:
        """Reserve one active-or-waiting position without waiting indefinitely."""

        if self._closed:
            raise RuntimeError("query GPU executor is closed")
        try:
            return _GpuReservation(self, self._queue_tokens.get_nowait())
        except asyncio.QueueEmpty as error:
            self._refusals_total += 1
            raise QueryAdmissionRejected("local query GPU queue is full") from error

    async def run(self, function: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
        reservation = self.reserve()
        try:
            return await reservation.run(function, *args, **kwargs)
        finally:
            reservation.release()

    async def aclose(self) -> None:
        """Finish queued worker futures before joining the bounded pool."""

        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self._thread_pool.shutdown, wait=True, cancel_futures=False)


@dataclass
class _EmbeddingBatchItem:
    texts: tuple[str, ...]
    reservation: _GpuReservation
    future: asyncio.Future[tuple[QueryEmbedding, ...]]


class _EmbeddingMicroBatcher:
    """Optional, bounded coalescing for concurrent query embedding calls."""

    def __init__(
        self,
        *,
        settings: QueryPathSettings,
        executor: QueryGpuExecutor,
        encode: Callable[[list[str]], tuple[QueryEmbedding, ...]],
    ) -> None:
        self._settings = settings
        self._executor = executor
        self._encode = encode
        self._pending: list[_EmbeddingBatchItem] = []
        self._lock = asyncio.Lock()
        self._scheduled_flush: asyncio.Task[None] | None = None
        self._active_flushes: set[asyncio.Task[None]] = set()
        self._closed = False

    async def submit(self, texts: tuple[str, ...]) -> tuple[QueryEmbedding, ...]:
        reservation = self._executor.reserve()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[QueryEmbedding, ...]] = loop.create_future()
        item = _EmbeddingBatchItem(texts=texts, reservation=reservation, future=future)
        async with self._lock:
            if self._closed:
                reservation.release()
                raise RuntimeError("query embedding microbatcher is closed")
            self._pending.append(item)
            if self._scheduled_flush is None:
                self._scheduled_flush = asyncio.create_task(self._flush_after_window())
        return await future

    async def _flush_after_window(self) -> None:
        await asyncio.sleep(self._settings.microbatch_window_seconds)
        current_task = asyncio.current_task()
        async with self._lock:
            batch = self._pending
            self._pending = []
            self._scheduled_flush = None
            if current_task is not None:
                self._active_flushes.add(current_task)
        if not batch:
            if current_task is not None:
                self._active_flushes.discard(current_task)
            return
        flattened = [text for item in batch for text in item.texts]
        try:
            vectors = await batch[0].reservation.run(self._encode, flattened)
            if len(vectors) != len(flattened):
                raise RuntimeError("embedding microbatch returned an invalid vector count")
            cursor = 0
            for item in batch:
                size = len(item.texts)
                value = vectors[cursor:cursor + size]
                cursor += size
                if not item.future.done():
                    item.future.set_result(value)
        except BaseException as error:
            for item in batch:
                if not item.future.done():
                    item.future.set_exception(
                        RuntimeError("query embedding microbatch was cancelled")
                        if isinstance(error, asyncio.CancelledError)
                        else error
                    )
            if isinstance(error, asyncio.CancelledError):
                raise
        finally:
            for item in batch:
                item.reservation.release()
            if current_task is not None:
                self._active_flushes.discard(current_task)

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            scheduled, self._scheduled_flush = self._scheduled_flush, None
            active = tuple(self._active_flushes)
            pending, self._pending = self._pending, []
        tasks = tuple(task for task in (scheduled, *active) if task is not None)
        for task in tasks:
            task.cancel()
        if tasks:
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._active_flushes.difference_update(tasks)
        for item in pending:
            if not item.future.done():
                item.future.set_exception(RuntimeError("query embedding microbatcher is closed"))
            item.reservation.release()


class FlagEmbeddingQueryEmbedder(LocalQueryEmbedder):
    """BGE-M3 query encoder using a bounded local thread pool and GPU slots."""

    def __init__(
        self,
        model: FlagEmbeddingEncodeModel,
        *,
        settings: QueryPathSettings,
        executor: QueryGpuExecutor,
        token_counter: Callable[[str], int],
    ) -> None:
        self._model = model
        self._settings = settings
        self._executor = executor
        self._token_counter = token_counter
        self._microbatcher = (
            _EmbeddingMicroBatcher(settings=settings, executor=executor, encode=self._encode)
            if settings.microbatch_enabled
            else None
        )

    def resident_module(self) -> object | None:
        """The FlagEmbedding ``nn.Module`` for read-only memory attribution."""

        return getattr(self._model, "model", None)

    async def embed_queries(self, texts: Sequence[str]) -> tuple[QueryEmbedding, ...]:
        normalized = _validated_texts(texts, name="embedding query")
        if any(self._token_counter(text) > self._settings.embedding_max_length for text in normalized):
            raise ValueError("embedding query exceeds embedding_max_length")
        if self._microbatcher is not None:
            return await self._microbatcher.submit(normalized)
        return await self._executor.run(self._encode, list(normalized))

    async def embed_dense_queries(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        """Compatibility accessor for a dense-only consumer during migration."""

        return tuple(embedding.dense for embedding in await self.embed_queries(texts))

    async def observe_existing_hybrid_contract(self, texts: Sequence[str]) -> HybridContractObservation:
        """Record same-model hybrid evidence without a second model allocation.

        The deployed hybrid service uses FlagEmbedding's default-normalized
        BGE-M3 constructor.  This probe checks that pinned default first, then
        performs the exact local dense+sparse encode once through this provider.
        It returns shape/norm/count metadata only, never query text or vectors.
        """

        version = _require_flag_embedding_default_normalization(
            self._model,
            expected_version=self._settings.flag_embedding_version,
        )
        embeddings = await self.embed_queries(texts)
        return HybridContractObservation(
            flag_embedding_version=version,
            max_length=self._settings.embedding_max_length,
            embedding_count=len(embeddings),
            dense_dimensions=tuple(len(embedding.dense) for embedding in embeddings),
            dense_l2_norms=tuple(math.sqrt(sum(value * value for value in embedding.dense)) for embedding in embeddings),
            sparse_term_counts=tuple(len(embedding.sparse.indices) for embedding in embeddings),
            sparse_indices_canonical=all(
                tuple(sorted(embedding.sparse.indices)) == embedding.sparse.indices
                and len(set(embedding.sparse.indices)) == len(embedding.sparse.indices)
                for embedding in embeddings
            ),
        )

    async def measure_existing_hybrid_parity(self, texts: Sequence[str]) -> HybridParityReceipt:
        """Compare legacy hybrid and explicit local encodes on one BGE object.

        The retired hybrid service constructed ``BGEM3FlagModel`` with its
        default normalization and encoded dense+sparse vectors at 8192 tokens.
        The local query provider constructs the same revision with explicit
        normalization.  This runs both encode call shapes against that one
        already-loaded object, avoiding a second CUDA model allocation.  It
        reports measured differences instead of applying an invented cutoff.
        """

        normalized = _validated_texts(texts, name="hybrid parity probe")
        if any(self._token_counter(text) > self._settings.embedding_max_length for text in normalized):
            raise ValueError("hybrid parity probe exceeds embedding_max_length")
        version = _require_flag_embedding_default_normalization(
            self._model,
            expected_version=self._settings.flag_embedding_version,
        )
        return await self._executor.run(self._measure_existing_hybrid_parity, list(normalized), version)

    def _measure_existing_hybrid_parity(self, texts: list[str], version: str) -> HybridParityReceipt:
        # Old `HybridEmbeddingService.embed` used this exact encode shape. Its
        # four-item default becomes the actual probe size for smaller batches.
        legacy = self._model.encode(
            texts,
            batch_size=min(4, len(texts)),
            max_length=self._settings.embedding_max_length,
            return_dense=True,
            return_sparse=True,
            return_colbert_vecs=False,
        )
        # This mirrors the explicit local query provider's current encode.
        local = self._model.encode(
            texts,
            batch_size=self._settings.embedding_batch_size,
            max_length=self._settings.embedding_max_length,
            return_dense=True,
            return_sparse=True,
            return_colbert_vecs=False,
        )
        legacy_vectors = self._validated_encoded_embeddings(legacy, expected_count=len(texts))
        local_vectors = self._validated_encoded_embeddings(local, expected_count=len(texts))
        comparisons = tuple(
            compare_embedding_vectors(old.dense, new.dense)
            for old, new in zip(legacy_vectors, local_vectors, strict=True)
        )
        return HybridParityReceipt(
            flag_embedding_version=version,
            normalize_embeddings=True,
            probe_count=len(texts),
            dense_cosine=min(item.cosine_similarity for item in comparisons),
            dense_max_abs_difference=max(item.max_absolute_difference for item in comparisons),
            sparse_token_ids_exact=all(
                old.sparse.indices == new.sparse.indices
                for old, new in zip(legacy_vectors, local_vectors, strict=True)
            ),
            sparse_values_exact=all(
                old.sparse.values == new.sparse.values
                for old, new in zip(legacy_vectors, local_vectors, strict=True)
            ),
        )

    def _validated_encoded_embeddings(
        self, encoded: object, *, expected_count: int
    ) -> tuple[QueryEmbedding, ...]:
        dense = encoded.get("dense_vecs") if isinstance(encoded, dict) else None
        sparse = encoded.get("lexical_weights") if isinstance(encoded, dict) else None
        dense_values = dense.tolist() if hasattr(dense, "tolist") else dense
        sparse_values = sparse.tolist() if hasattr(sparse, "tolist") else sparse
        if not isinstance(dense_values, list) or len(dense_values) != expected_count:
            raise RuntimeError("local BGE model returned an invalid embedding count")
        if not isinstance(sparse_values, list) or len(sparse_values) != expected_count:
            raise RuntimeError("local BGE model returned an invalid sparse embedding count")
        return tuple(
            QueryEmbedding(
                dense=_validated_vector(
                    vector,
                    self._settings.index_embedding_dimensions,
                    require_l2_normalized=self._settings.index_embeddings_l2_normalized,
                ),
                sparse=_validated_sparse_embedding(weights),
            )
            for vector, weights in zip(dense_values, sparse_values, strict=True)
        )

    def _encode(self, texts: list[str]) -> tuple[QueryEmbedding, ...]:
        encoded = self._model.encode(
            texts,
            batch_size=self._settings.embedding_batch_size,
            max_length=self._settings.embedding_max_length,
            return_dense=True,
            return_sparse=True,
            return_colbert_vecs=False,
        )
        return self._validated_encoded_embeddings(encoded, expected_count=len(texts))

    async def aclose(self) -> None:
        if self._microbatcher is not None:
            await self._microbatcher.aclose()


class FlagEmbeddingQueryReranker(LocalQueryReranker):
    """FlagReranker query scorer behind the same bounded local GPU executor."""

    def __init__(
        self,
        model: FlagEmbeddingRerankerModel,
        *,
        settings: QueryPathSettings,
        executor: QueryGpuExecutor,
        pair_token_counter: Callable[[str, str], int],
    ) -> None:
        self._model = model
        self._settings = settings
        self._executor = executor
        self._pair_token_counter = pair_token_counter

    def resident_module(self) -> object | None:
        """The FlagReranker ``nn.Module`` for read-only memory attribution."""

        return getattr(self._model, "model", None)

    async def rerank(self, query: str, documents: Sequence[str]) -> tuple[RerankResult, ...]:
        """Rank the bounded candidate set for retrieval composition only."""

        results = await self.score_all(query, documents)
        return tuple(sorted(results, key=lambda result: (-result.score, result.index))[: self._settings.rerank_top_k_out])

    async def score_all(self, query: str, documents: Sequence[str]) -> tuple[RerankResult, ...]:
        """Score every submitted candidate in its original input order.

        The local HTTP endpoint returns these complete, index-addressable
        results.  The backend, rather than this provider, owns any top-k
        retention decision so it cannot lose score provenance.
        """

        normalized_query = _validated_texts((query,), name="rerank query")[0]
        normalized_documents = _validated_texts(documents, name="rerank document")
        if len(normalized_documents) > self._settings.rerank_top_k_in:
            raise ValueError("rerank document count exceeds rerank_top_k_in")
        if any(
            self._pair_token_counter(normalized_query, document) > self._settings.rerank_max_length
            for document in normalized_documents
        ):
            raise ValueError("rerank query-document pair exceeds rerank_max_length")
        return await self._executor.run(self._score_all, normalized_query, list(normalized_documents))

    def _score_all(self, query: str, documents: list[str]) -> tuple[RerankResult, ...]:
        raw_scores = self._model.compute_score(
            [[query, document] for document in documents],
            batch_size=self._settings.rerank_batch_size,
            max_length=self._settings.rerank_max_length,
        )
        values = raw_scores.tolist() if hasattr(raw_scores, "tolist") else raw_scores
        if isinstance(values, Real) and not isinstance(values, bool):
            values = [values]
        if not isinstance(values, (list, tuple)) or len(values) != len(documents):
            raise RuntimeError("local reranker model returned an invalid score count")
        results = tuple(
            RerankResult(index=index, score=float(score))
            for index, score in enumerate(values)
            if isinstance(score, (float, int)) and not isinstance(score, bool) and math.isfinite(float(score))
        )
        if len(results) != len(documents):
            raise RuntimeError("local reranker model returned an invalid score")
        return results


def load_flag_embedding_models(
    *,
    embedding_model_path: str,
    reranker_model_path: str,
    embedding_contract: LoadedEmbeddingContract,
    settings: QueryPathSettings,
) -> tuple[FlagEmbeddingEncodeModel, FlagEmbeddingRerankerModel]:
    """Load both query models into the same process/GPU without deployment logic.

    The runtime owns when this factory is called.  It does no network access and
    makes the BGE normalization contract explicit rather than relying on a
    library default that could diverge from the active index profile.
    """

    settings.validate_loaded_embedding_contract(embedding_contract)

    from FlagEmbedding import BGEM3FlagModel, FlagReranker

    embedder = BGEM3FlagModel(
        embedding_model_path,
        use_fp16=True,
        normalize_embeddings=settings.index_embeddings_l2_normalized,
        devices="cuda:0",
    )
    reranker = FlagReranker(reranker_model_path, use_fp16=True, devices="cuda:0")
    return embedder, reranker


def build_local_query_providers(
    *,
    embedding_model_path: str,
    reranker_model_path: str,
    embedding_contract: LoadedEmbeddingContract,
    settings: QueryPathSettings,
) -> tuple[FlagEmbeddingQueryEmbedder, FlagEmbeddingQueryReranker, QueryGpuExecutor]:
    """Co-load local query-only models and bind their real tokenizers.

    Deployment validates the read-only manifest and weight/config details before
    calling this helper.  The returned providers still do no HTTP, Qdrant, or
    indexing work; B's application receives them by interface injection.
    """

    embedder_model, reranker_model = load_flag_embedding_models(
        embedding_model_path=embedding_model_path,
        reranker_model_path=reranker_model_path,
        embedding_contract=embedding_contract,
        settings=settings,
    )
    embedding_tokenizer = _require_tokenizer(embedder_model, "embedding")
    reranker_tokenizer = _require_tokenizer(reranker_model, "reranker")
    executor = QueryGpuExecutor(settings)
    return (
        FlagEmbeddingQueryEmbedder(
            embedder_model,
            settings=settings,
            executor=executor,
            token_counter=lambda text: _token_count(embedding_tokenizer, text),
        ),
        FlagEmbeddingQueryReranker(
            reranker_model,
            settings=settings,
            executor=executor,
            pair_token_counter=lambda query, document: _token_count(reranker_tokenizer, query, document),
        ),
        executor,
    )


def _validated_texts(texts: Sequence[str], *, name: str) -> tuple[str, ...]:
    values = tuple(texts)
    if not values or any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError(f"{name} must contain nonempty text")
    return values


def _validated_vector(
    vector: object,
    expected_dimensions: int,
    *,
    require_l2_normalized: bool = False,
) -> tuple[float, ...]:
    values = vector.tolist() if hasattr(vector, "tolist") else vector
    if not isinstance(values, (list, tuple)) or len(values) != expected_dimensions:
        raise RuntimeError("local BGE model returned an incompatible embedding dimension")
    converted = tuple(float(value) for value in values)
    if any(
        isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(float(value))
        for value in values
    ) or not any(converted):
        raise RuntimeError("local BGE model returned an invalid embedding")
    if require_l2_normalized and not math.isclose(
        math.sqrt(sum(value * value for value in converted)), 1.0, rel_tol=1e-3, abs_tol=1e-3
    ):
        raise RuntimeError("local BGE model returned an embedding incompatible with normalized index vectors")
    return converted


def _validated_sparse_embedding(weights: object) -> SparseEmbedding:
    """Validate BGE lexical weights without silently fabricating sparse terms."""

    if not isinstance(weights, dict):
        raise RuntimeError("local BGE model returned an invalid sparse embedding")
    items: list[tuple[int, float]] = []
    for raw_index, raw_weight in weights.items():
        index = _sparse_token_index(raw_index)
        if isinstance(raw_weight, bool) or not isinstance(raw_weight, Real):
            raise RuntimeError("local BGE model returned an invalid sparse embedding")
        weight = float(raw_weight)
        if weight < 0 or not math.isfinite(weight):
            raise RuntimeError("local BGE model returned an invalid sparse embedding")
        items.append((index, weight))
    items.sort(key=lambda item: item[0])
    if len({index for index, _ in items}) != len(items):
        raise RuntimeError("local BGE model returned duplicate sparse token ids")
    return SparseEmbedding(
        indices=tuple(index for index, _ in items),
        values=tuple(weight for _, weight in items),
    )


def _sparse_token_index(value: object) -> int:
    if isinstance(value, bool):
        raise RuntimeError("local BGE model returned an invalid sparse embedding")
    if isinstance(value, Integral) and not isinstance(value, bool) and 0 <= int(value) <= 2**32 - 1:
        return int(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and (value == "0" or not value.startswith("0")):
        return int(value)
    raise RuntimeError("local BGE model returned an invalid sparse embedding")


def _require_flag_embedding_default_normalization(model: object, *, expected_version: str) -> str:
    """Prove the old hybrid default and local explicit normalization agree."""

    try:
        version = importlib.metadata.version("FlagEmbedding")
    except importlib.metadata.PackageNotFoundError as error:
        raise RuntimeError("pinned FlagEmbedding package is unavailable") from error
    if version != expected_version:
        raise RuntimeError("FlagEmbedding package version does not match the query contract")
    try:
        parameter = inspect.signature(type(model).__init__).parameters.get("normalize_embeddings")
    except (TypeError, ValueError) as error:
        raise RuntimeError("FlagEmbedding normalization default cannot be verified") from error
    if parameter is None or parameter.default is not True:
        raise RuntimeError("FlagEmbedding default normalization is incompatible with the hybrid contract")
    configured = getattr(model, "normalize_embeddings", True)
    if configured is not True:
        raise RuntimeError("loaded FlagEmbedding model is not normalized for the hybrid contract")
    return version


def compare_embedding_vectors(
    indexed_provider_vector: Sequence[float], local_provider_vector: Sequence[float]
) -> EmbeddingParityReport:
    """Describe a read-only same-query parity probe without claiming bit equality.

    The deployment owner may call this only after obtaining two independently
    produced query vectors.  It does not contact a model, index, or database.
    Floating-point kernel and provider differences are reported, not hidden.
    """

    if len(indexed_provider_vector) != len(local_provider_vector) or not indexed_provider_vector:
        raise ValueError("embedding parity vectors must have the same nonzero dimension")
    indexed = _validated_vector(indexed_provider_vector, len(indexed_provider_vector))
    local = _validated_vector(local_provider_vector, len(local_provider_vector))
    dot = sum(left * right for left, right in zip(indexed, local, strict=True))
    left_norm = math.sqrt(sum(value * value for value in indexed))
    right_norm = math.sqrt(sum(value * value for value in local))
    if not left_norm or not right_norm:
        raise ValueError("embedding parity vectors must have nonzero norms")
    return EmbeddingParityReport(
        dimensions=len(indexed),
        cosine_similarity=dot / (left_norm * right_norm),
        max_absolute_difference=max(abs(left - right) for left, right in zip(indexed, local, strict=True)),
    )


def _require_tokenizer(model: object, name: str) -> FlagEmbeddingTokenizer:
    tokenizer = getattr(model, "tokenizer", None)
    if not callable(tokenizer):
        raise RuntimeError(f"local {name} model has no tokenizer for input-bound validation")
    return tokenizer


def _token_count(tokenizer: FlagEmbeddingTokenizer, *texts: str) -> int:
    encoded = tokenizer(*texts, add_special_tokens=True, truncation=False)
    # Hugging Face tokenizers return ``BatchEncoding``, a Mapping rather than
    # a concrete dict.  Treating it as a dict rejects valid inputs before any
    # model work starts.
    token_ids = encoded.get("input_ids") if isinstance(encoded, Mapping) else None
    if not isinstance(token_ids, list):
        raise RuntimeError("local model tokenizer returned invalid token ids")
    return len(token_ids)
