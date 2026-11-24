"""Local, query-only FlagEmbedding providers with bounded GPU admission.

The classes here deliberately know nothing about Modal deployment, HTTP,
Qdrant, indexing, or collection creation.  A runtime can move either provider
to another GPU by substituting the two small protocols below.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from contextvars import Context, ContextVar
from functools import partial
import importlib.metadata
import inspect
import math
from numbers import Integral, Real
import time
from typing import Generic, Protocol, TypeVar

from scr.gpu_modal.shared import json_log

from .config import LoadedEmbeddingContract, QueryPathSettings
from .rerank_direct import DirectPairScorer, EncodedPairs, parity_check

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


# ---------------------------------------------------------------------------
# Safe per-request and per-batch telemetry (plan 2026-11-10, phase 1).
#
# Every line is one ``gpu_request`` JSON object of allowlisted scalars, written
# by the GPU's own renderer (``scr.gpu_modal.shared.json_log``): a route label,
# an HTTP status, durations, queue waits, batch sizes, a fixed refusal reason
# and the caller's opaque request/trace ids.  Never request text, a model
# output, a URL or an error message.
# ---------------------------------------------------------------------------

GPU_METRIC_EVENT = "gpu_request"


def emit_gpu_metric(**fields: object) -> None:
    """Write one safe ``gpu_request`` line; telemetry never fails the request."""

    json_log.emit(GPU_METRIC_EVENT, **fields)


@dataclass
class GpuRequestTelemetry:
    """What one request's handlers learned for its single ``gpu_request`` line."""

    queue_wait_ms: int | None = None
    batch_size: int | None = None
    refusal_reason: str | None = None
    # Plan 2026-11-24 (Part 6): a non-streamed chat's token counts from the
    # model's own ``usage``, so GPU work per route can be measured.  Counts only.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None


_REQUEST_TELEMETRY: ContextVar[GpuRequestTelemetry | None] = ContextVar("rag_gpu_request_telemetry", default=None)


def current_request_telemetry() -> GpuRequestTelemetry | None:
    return _REQUEST_TELEMETRY.get()


@contextmanager
def gpu_request_scope(
    telemetry: GpuRequestTelemetry, *, request_id: str | None, trace_id: str | None
) -> Iterator[None]:
    """Bind the request's telemetry holder and its correlation ids to this context."""

    token = _REQUEST_TELEMETRY.set(telemetry)
    try:
        with json_log.correlation_scope(request_id=request_id, trace_id=trace_id):
            yield
    finally:
        _REQUEST_TELEMETRY.reset(token)


def _elapsed_ms(started: float, ended: float) -> int:
    return max(0, int((ended - started) * 1000))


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
        return await self.run_on(self._executor._thread_pool, function, *args, **kwargs)

    async def run_on(
        self, pool: ThreadPoolExecutor, function: Callable[..., _T], /, *args: object, **kwargs: object
    ) -> _T:
        """Run on ``pool`` (a model lane's own thread, or the shared pool) under one GPU slot."""

        async with self._executor._gpu_semaphore:
            loop = asyncio.get_running_loop()
            future: Future[_T] = loop.run_in_executor(
                pool,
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


_Item = TypeVar("_Item")
_Result = TypeVar("_Result")


@dataclass
class _LaneEntry(Generic[_Item, _Result]):
    item: _Item
    units: int
    reservation: _GpuReservation
    future: asyncio.Future[_Result]
    enqueued_at: float = 0.0
    queue_wait_ms: int = 0
    batch_size: int = 0


class ModelLane(Generic[_Item, _Result]):
    """One local model's only thread, fed by a bounded coalescing queue (2026-11-09).

    Everything that touches the model *or its tokenizer* (input-bound token
    counts, encode/score calls, the parity probe) runs on one dedicated
    thread, so a Hugging Face fast tokenizer is never used by two threads at
    once ("Already borrowed").  Requests that arrive while the model is busy
    are coalesced into its next call, up to ``max_units`` (texts or pairs), as
    continuous-batching servers do (Hugging Face text-embeddings-inference).
    Each request still holds one ``QueryGpuExecutor`` reservation from submit
    to result, so the queue stays bounded and a full queue is still
    ``QueryAdmissionRejected`` (503 Retry-After).

    ``process`` gets the queued items in order and returns one outcome per
    item: its result, or the exception that item alone fails with.  An
    exception raised by ``process`` itself fails every item of that call.
    """

    def __init__(
        self,
        *,
        name: str,
        executor: QueryGpuExecutor,
        process: Callable[[list[_Item]], Sequence[_Result | Exception]],
        units: Callable[[_Item], int],
        max_units: int,
        window_seconds: float,
    ) -> None:
        if max_units < 1:
            raise ValueError("model lane max_units must be positive")
        self._name = name
        self._executor = executor
        self._process = process
        self._units = units
        self._max_units = max_units
        self._window_seconds = window_seconds
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"rag-query-{name}")
        self._pending: deque[_LaneEntry[_Item, _Result]] = deque()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker: asyncio.Task[None] | None = None
        self._closed = False
        self.calls_total = 0

    async def submit(self, item: _Item) -> _Result:
        """Queue one request and wait for its own outcome."""

        if self._closed:
            raise RuntimeError(f"{self._name} model lane is closed")
        reservation = self._executor.reserve()
        future: asyncio.Future[_Result] = asyncio.get_running_loop().create_future()
        entry = _LaneEntry(item, max(1, self._units(item)), reservation, future, enqueued_at=time.monotonic())
        self._pending.append(entry)
        self._start_worker()
        assert self._wake is not None
        self._wake.set()
        try:
            return await future
        finally:
            telemetry = current_request_telemetry()
            if telemetry is not None and entry.batch_size:
                # The request's own wait for its model call, and the call's size.
                telemetry.queue_wait_ms = max(telemetry.queue_wait_ms or 0, entry.queue_wait_ms)
                telemetry.batch_size = max(telemetry.batch_size or 0, entry.batch_size)

    async def call(self, function: Callable[..., _T], /, *args: object) -> _T:
        """Run one function on this lane's thread (never beside a coalesced call)."""

        if self._closed:
            raise RuntimeError(f"{self._name} model lane is closed")
        reservation = self._executor.reserve()
        try:
            return await reservation.run_on(self._pool, function, *args)
        finally:
            reservation.release()

    def _start_worker(self) -> None:
        loop = asyncio.get_running_loop()
        if self._wake is None or self._loop is not loop:
            # An event and a task belong to one loop; a new loop (a test, a
            # restarted server) gets its own.
            self._loop, self._wake, self._worker = loop, asyncio.Event(), None
        if self._worker is None or self._worker.done():
            # A fresh context: the lane serves every request, so it must not
            # inherit the first submitter's request ids into its batch lines.
            self._worker = asyncio.create_task(
                self._drain(), name=f"rag-query-{self._name}-lane", context=Context()
            )

    def _take(self) -> list[_LaneEntry[_Item, _Result]]:
        """The next call's entries in order: at least one, then up to ``max_units``."""

        batch: list[_LaneEntry[_Item, _Result]] = []
        units = 0
        while self._pending:
            entry = self._pending[0]
            if entry.future.done():  # its caller went away while it waited
                self._pending.popleft()
                entry.reservation.release()
                continue
            if batch and units + entry.units > self._max_units:
                break
            batch.append(self._pending.popleft())
            units += entry.units
        return batch

    async def _drain(self) -> None:
        assert self._wake is not None
        while not self._closed:
            if not self._pending:
                self._wake.clear()
                await self._wake.wait()
                continue
            if self._window_seconds:
                await asyncio.sleep(self._window_seconds)
            batch = self._take()
            if not batch:
                continue
            started = time.monotonic()
            for entry in batch:
                entry.queue_wait_ms = _elapsed_ms(entry.enqueued_at, started)
                entry.batch_size = len(batch)
            failure: Exception | None = None
            try:
                outcomes = list(
                    await batch[0].reservation.run_on(self._pool, self._process, [entry.item for entry in batch])
                )
                if len(outcomes) != len(batch):
                    raise RuntimeError(f"{self._name} model lane returned an invalid outcome count")
            except asyncio.CancelledError:
                for entry in batch:
                    _settle(entry, RuntimeError(f"{self._name} model lane was cancelled"))
                raise
            except Exception as error:  # the whole call failed: every item of it fails
                outcomes = [error] * len(batch)
                failure = error
            self.calls_total += 1
            self._log_batch(batch, started=started, failure=failure)
            for entry, outcome in zip(batch, outcomes, strict=True):
                _settle(entry, outcome)

    def _log_batch(
        self, batch: list[_LaneEntry[_Item, _Result]], *, started: float, failure: Exception | None
    ) -> None:
        """One ``gpu_request`` line per model call (never per request): size, units, waits, time."""

        emit_gpu_metric(
            route_label=f"{self._name}_lane",
            batch_size=len(batch),
            count=sum(entry.units for entry in batch),
            queue_wait_ms=max(entry.queue_wait_ms for entry in batch),
            duration_ms=_elapsed_ms(started, time.monotonic()),
            outcome="failure" if failure is not None else "success",
            **({"refusal_reason": "batch_failed", "error_class": type(failure).__name__} if failure is not None else {}),
        )

    async def aclose(self) -> None:
        """Fail queued requests, stop the worker, then join the lane thread."""

        if self._closed:
            return
        self._closed = True
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        while self._pending:
            _settle(self._pending.popleft(), RuntimeError(f"{self._name} model lane is closed"))
        await asyncio.to_thread(self._pool.shutdown, wait=True, cancel_futures=False)


def _settle(entry: _LaneEntry[_Item, _Result], outcome: object) -> None:
    """Deliver one outcome (once) and release the entry's queue position."""

    if not entry.future.done():
        if isinstance(outcome, BaseException):
            entry.future.set_exception(outcome)
        else:
            entry.future.set_result(outcome)  # type: ignore[arg-type]
    entry.reservation.release()


class FlagEmbeddingQueryEmbedder(LocalQueryEmbedder):
    """BGE-M3 query encoder on its own model lane (one thread, coalesced calls)."""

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
        self._lane: ModelLane[tuple[str, ...], tuple[QueryEmbedding, ...]] = ModelLane(
            name="embedding",
            executor=executor,
            process=self._encode_requests,
            units=len,
            max_units=settings.embedding_lane_max_texts,
            window_seconds=settings.model_lane_window_seconds,
        )

    @property
    def lane(self) -> "ModelLane[tuple[str, ...], tuple[QueryEmbedding, ...]]":
        return self._lane

    def resident_module(self) -> object | None:
        """The FlagEmbedding ``nn.Module`` for read-only memory attribution."""

        return getattr(self._model, "model", None)

    async def embed_queries(self, texts: Sequence[str]) -> tuple[QueryEmbedding, ...]:
        # The token count uses the model's tokenizer, so it runs on the lane
        # thread with the encode (``_encode_requests``), never here.
        return await self._lane.submit(_validated_texts(texts, name="embedding query"))

    async def embed_dense_queries(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        """Compatibility accessor for a dense-only consumer during migration."""

        return tuple(embedding.dense for embedding in await self.embed_queries(texts))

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
        version = _require_flag_embedding_default_normalization(
            self._model,
            expected_version=self._settings.flag_embedding_version,
        )
        return await self._lane.call(self._measure_existing_hybrid_parity, list(normalized), version)

    def _measure_existing_hybrid_parity(self, texts: list[str], version: str) -> HybridParityReceipt:
        if any(self._token_counter(text) > self._settings.embedding_max_length for text in texts):
            raise ValueError("hybrid parity probe exceeds embedding_max_length")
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

    def _encode_requests(
        self, requests: list[tuple[str, ...]]
    ) -> list[tuple[QueryEmbedding, ...] | Exception]:
        """Encode every valid request in one model call (lane thread only)."""

        outcomes: list[tuple[QueryEmbedding, ...] | Exception | None] = [None] * len(requests)
        valid: list[int] = []
        for position, texts in enumerate(requests):
            if any(self._token_counter(text) > self._settings.embedding_max_length for text in texts):
                outcomes[position] = ValueError("embedding query exceeds embedding_max_length")
            else:
                valid.append(position)
        if valid:
            flattened = [text for position in valid for text in requests[position]]
            try:
                vectors = self._encode(flattened)
            except Exception as error:
                for position in valid:
                    outcomes[position] = error
            else:
                cursor = 0
                for position in valid:
                    size = len(requests[position])
                    outcomes[position] = vectors[cursor:cursor + size]
                    cursor += size
        return [outcome for outcome in outcomes if outcome is not None]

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
        await self._lane.aclose()


class FlagEmbeddingQueryReranker(LocalQueryReranker):
    """FlagReranker query scorer on its own model lane (one thread, coalesced calls)."""

    def __init__(
        self,
        model: FlagEmbeddingRerankerModel,
        *,
        settings: QueryPathSettings,
        executor: QueryGpuExecutor,
        pair_token_counter: Callable[[str, str], int],
        direct_scorer: "DirectPairScorer | None" = None,
    ) -> None:
        self._model = model
        self._settings = settings
        self._executor = executor
        self._pair_token_counter = pair_token_counter
        # Plan 2026-11-11: the one-pass scorer, enabled only after start-up parity.
        self._direct = direct_scorer
        self._lane: ModelLane[tuple[str, tuple[str, ...]], tuple[RerankResult, ...]] = ModelLane(
            name="rerank",
            executor=executor,
            process=self._score_requests,
            units=lambda request: len(request[1]),
            max_units=settings.rerank_lane_max_pairs,
            window_seconds=settings.model_lane_window_seconds,
        )

    @property
    def lane(self) -> "ModelLane[tuple[str, tuple[str, ...]], tuple[RerankResult, ...]]":
        return self._lane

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
        # The pair token count uses the model's tokenizer, so it runs on the
        # lane thread with the scoring (``_score_requests``), never here.
        return await self._lane.submit((normalized_query, normalized_documents))

    async def aclose(self) -> None:
        await self._lane.aclose()

    def _score_requests(
        self, requests: list[tuple[str, tuple[str, ...]]]
    ) -> list[tuple[RerankResult, ...] | Exception]:
        """Score every valid request's pairs in one model call (lane thread only)."""

        if self._direct is not None:
            return self._score_requests_direct(requests)
        outcomes: list[tuple[RerankResult, ...] | Exception | None] = [None] * len(requests)
        valid: list[int] = []
        for position, (query, documents) in enumerate(requests):
            if any(self._pair_token_counter(query, document) > self._settings.rerank_max_length for document in documents):
                outcomes[position] = ValueError("rerank query-document pair exceeds rerank_max_length")
            else:
                valid.append(position)
        if valid:
            pairs = [[requests[position][0], document] for position in valid for document in requests[position][1]]
            try:
                scores = self._scores(pairs)
            except Exception as error:
                for position in valid:
                    outcomes[position] = error
            else:
                cursor = 0
                for position in valid:
                    size = len(requests[position][1])
                    outcomes[position] = _rerank_results(scores[cursor:cursor + size])
                    cursor += size
        return [outcome for outcome in outcomes if outcome is not None]

    def _score_requests_direct(
        self, requests: list[tuple[str, tuple[str, ...]]]
    ) -> list[tuple[RerankResult, ...] | Exception]:
        """The one-pass path: one tokenization serves the length check and the scoring."""

        assert self._direct is not None
        pairs = [[query, document] for query, documents in requests for document in documents]
        try:
            encoded = self._direct.encode(pairs)
        except Exception as error:  # the tokenizer failed: every request fails as one model call would
            return [error for _ in requests]
        outcomes: list[tuple[RerankResult, ...] | Exception] = []
        valid_rows: list[int] = []
        spans: list[tuple[int, int] | None] = []
        cursor = 0
        for _query, documents in requests:
            span = (cursor, cursor + len(documents))
            cursor += len(documents)
            if any(length > self._settings.rerank_max_length for length in encoded.lengths[span[0]:span[1]]):
                spans.append(None)
            else:
                spans.append(span)
                valid_rows.extend(range(*span))
        scores: dict[int, float] = {}
        failure: Exception | None = None
        if valid_rows:
            subset = EncodedPairs(input_ids=[encoded.input_ids[i] for i in valid_rows],
                                  attention_mask=[encoded.attention_mask[i] for i in valid_rows])
            try:
                values = self._direct.score_encoded(subset)
            except Exception as error:
                failure = error
            else:
                scores = dict(zip(valid_rows, values))
        for span in spans:
            if span is None:
                outcomes.append(ValueError("rerank query-document pair exceeds rerank_max_length"))
            elif failure is not None:
                outcomes.append(failure)
            else:
                outcomes.append(_rerank_results([scores[i] for i in range(*span)]))
        return outcomes

    def _scores(self, pairs: list[list[str]]) -> list[object]:
        raw_scores = self._model.compute_score(
            pairs,
            batch_size=self._settings.rerank_batch_size,
            max_length=self._settings.rerank_max_length,
        )
        values = raw_scores.tolist() if hasattr(raw_scores, "tolist") else raw_scores
        if isinstance(values, Real) and not isinstance(values, bool):
            values = [values]
        if not isinstance(values, (list, tuple)) or len(values) != len(pairs):
            raise RuntimeError("local reranker model returned an invalid score count")
        return list(values)


def _rerank_results(values: Sequence[object]) -> tuple[RerankResult, ...] | RuntimeError:
    """One request's scores in its own candidate order, or the error that request fails with."""

    results = tuple(
        RerankResult(index=index, score=float(score))
        for index, score in enumerate(values)
        if isinstance(score, (float, int)) and not isinstance(score, bool) and math.isfinite(float(score))
    )
    if len(results) != len(values):
        return RuntimeError("local reranker model returned an invalid score")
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
    preloaded_models: tuple[FlagEmbeddingEncodeModel, FlagEmbeddingRerankerModel] | None = None,
) -> tuple[FlagEmbeddingQueryEmbedder, FlagEmbeddingQueryReranker, QueryGpuExecutor]:
    """Co-load local query-only models and bind their real tokenizers.

    Deployment validates the read-only manifest and weight/config details before
    calling this helper.  The returned providers still do no HTTP, Qdrant, or
    indexing work; B's application receives them by interface injection.
    ``preloaded_models`` are the objects ``load_flag_embedding_models`` already
    built while SGLang started (``query_models_preload=parallel_cpu``).
    """

    embedder_model, reranker_model = preloaded_models or load_flag_embedding_models(
        embedding_model_path=embedding_model_path,
        reranker_model_path=reranker_model_path,
        embedding_contract=embedding_contract,
        settings=settings,
    )
    embedding_tokenizer = _require_tokenizer(embedder_model, "embedding")
    reranker_tokenizer = _require_tokenizer(reranker_model, "reranker")
    executor = QueryGpuExecutor(settings)
    direct = _direct_rerank_scorer(reranker_model, reranker_tokenizer, settings)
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
            direct_scorer=direct,
        ),
        executor,
    )


def _direct_rerank_scorer(
    reranker_model: FlagEmbeddingRerankerModel, tokenizer: object, settings: QueryPathSettings,
) -> DirectPairScorer | None:
    """The one-pass scorer when configured and its start-up parity holds; else ``None`` (old path)."""

    if settings.rerank_scorer != "direct":
        return None
    module = getattr(reranker_model, "model", None)
    if module is None:
        json_log.emit("gpu_request", route_label="rerank_scorer_flag", refusal_reason="no_model_module")
        return None
    direct = DirectPairScorer(model=module, tokenizer=tokenizer,  # type: ignore[arg-type]
                              batch_size=settings.rerank_direct_batch_size, max_length=settings.rerank_max_length)

    def reference(pairs: list[list[str]]) -> list[float]:
        values = reranker_model.compute_score(pairs, batch_size=settings.rerank_batch_size,
                                              max_length=settings.rerank_max_length)
        values = values.tolist() if hasattr(values, "tolist") else values
        return [float(v) for v in (values if isinstance(values, (list, tuple)) else [values])]

    result = parity_check(direct=direct, reference=reference, max_delta=settings.rerank_direct_parity_max_delta)
    # One line per container start: which scorer serves, and the parity delta
    # in millionths of a logit (``count``), so the choice is visible in Modal's logs.
    json_log.emit(
        "gpu_request", route_label="rerank_scorer_direct" if result.passed else "rerank_scorer_flag",
        refusal_reason=result.reason,
        count=int(result.max_delta * 1_000_000) if math.isfinite(result.max_delta) else None,
    )
    return direct if result.passed else None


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
