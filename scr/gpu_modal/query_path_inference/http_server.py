"""Bounded HTTP surface for the co-resident query-only model runtime.

Modal's authenticated function proxy is the transport boundary.  This module
therefore accepts only model-shaped payloads and deliberately contains no
Raven authentication, Qdrant access, authorization filters, leases, indexing,
or persistence.  The owning local backend authenticates and authorizes before
it reaches this server.
"""

from __future__ import annotations

import asyncio
import functools
from contextlib import asynccontextmanager
import base64
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import logging
import math
import os
import re
import time
from typing import Any, Literal, Protocol, cast

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
import uvicorn

from scr.gpu_modal.shared.json_log import (
    configure_gpu_json_logging,
    safe_request_id,
    trace_id_from_traceparent,
)

from .config import QueryPathSettings
from .providers import (
    HYBRID_PARITY_PROBE_TEXTS,
    HybridParityReceipt,
    LocalQueryEmbedder,
    LocalQueryReranker,
    GpuRequestTelemetry,
    QueryAdmissionRejected,
    QueryEmbedding,
    RerankResult,
    current_request_telemetry,
    emit_gpu_metric,
    gpu_request_scope,
)
from .runtime import (
    QueryRuntime,
    default_query_model_paths,
    validate_hybrid_parity_receipt,
)
from .serving_metrics import (
    WrapperSample,
    filter_sglang_exposition,
    module_cuda_resident_bytes,
    render_wrapper_series,
    wrapper_cuda_allocator_bytes,
)
from .startup_timeline import mark
from .vision_wire_diagnostic import VisionWireDiagnostic

DENSE_EMBEDDING_MODEL = "bge-m3"
HYBRID_EMBEDDING_MODEL = "bge-m3-hybrid-v1"
RERANKER_MODEL = "bge-reranker-v2-m3"
LOCAL_CHAT_MODEL = "rag-query-medmo"
_COMPATIBLE_CHAT_MODELS = frozenset({LOCAL_CHAT_MODEL, "medmo-8b-fp8"})

MAX_MODEL_REQUEST_BYTES = 256 * 1024
# 14 -> 32 MiB (owner, 2026-11-16): four lossless images in one question.
MAX_CHAT_REQUEST_BYTES = 32 * 1024 * 1024
# Images one question may carry (2026-11-03); mirrors the gateway's
# ``MAX_CHAT_IMAGES`` and the application's ``MAX_QUESTION_IMAGES``.
MAX_CHAT_IMAGES = 4
# A text-only chat body may carry this many serialized bytes per token of the
# serving window.  12 reproduces the former 98,304-byte limit at 8192 tokens;
# the limit now follows ``sglang_context_length`` instead of pinning it.
NON_IMAGE_CHAT_BYTES_PER_CONTEXT_TOKEN = 12
MAX_CHAT_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CHAT_IMAGE_PIXELS = 1_638_400
MAX_CHAT_IMAGE_ASPECT_RATIO = 200.0
MAX_CHAT_MESSAGES = 64
_IMAGE_DATA_URL = re.compile(r"^data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/]+={0,2})$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_STREAM_TIMEOUT_ERROR_EVENT = b'data: {"error":{"code":"stream_timeout"}}\n\n'
METRICS_PATH = "/metrics"
PROMETHEUS_TEXT_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
MAX_SGLANG_METRICS_BYTES = 2 * 1024 * 1024
SGLANG_METRICS_TIMEOUT_SECONDS = 2.0
METRICS_SCRAPE_TIMEOUT_SECONDS = 8.0
_LOG = logging.getLogger(__name__)
#: Path -> the closed ``route_label`` of its ``gpu_request`` line.  Any other
#: path is ``unmatched``: a caller-chosen path never becomes a label.
_ROUTE_LABELS = {
    "/v1/chat/completions": "chat",
    "/v1/embeddings": "embeddings",
    "/v1/hybrid/embeddings": "hybrid_embeddings",
    "/v1/rerank": "rerank",
    "/readyz": "readyz",
    "/health": "health",
    "/internal/hybrid-parity": "hybrid_parity",
}
#: A refusal the handlers did not name gets one reason per status class.
#: ``X-RAG-Refusal`` of a chat that never reached SGLang (connect or pool failure).
SGLANG_NOT_REACHED = "sglang_not_reached"
_STATUS_REASONS = {400: "invalid_request", 408: "body_timeout", 413: "too_large", 503: "unavailable", 504: "timeout"}
#: Where the process identity's environment comes from; the Modal app serves
#: production only (CLAUDE.md: no staging), so that is the default.
OBSERVABILITY_ENVIRONMENT_VARIABLE = "RAG_ENVIRONMENT"


class _Runtime(Protocol):
    embedder: LocalQueryEmbedder | None
    reranker: LocalQueryReranker | None

    def readiness(self) -> object: ...


class _StartableRuntime(_Runtime, Protocol):
    async def start(self) -> object: ...

    async def aclose(self) -> None: ...


#: Upper bound on the startup hybrid self-check.  The check is two short BGE
#: encodes of three fixed strings plus two route-path encodes; on L4 it takes
#: seconds.  If it overruns, startup continues and hybrid keeps answering 503
#: until the (shielded) check finishes on its own.
HYBRID_STARTUP_SELF_CHECK_TIMEOUT_SECONDS = 120.0


class _HybridSelfCheckFailed(RuntimeError):
    """A self-check step failed; ``reason`` is a fixed code, never request or model text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _HybridParityCache:
    """One process-local, immutable outcome of the synthetic hybrid self-check.

    The check uses only the fixed public strings in ``HYBRID_PARITY_PROBE_TEXTS``
    and the already loaded BGE model.  It runs automatically once at container
    start (``create_app``'s lifespan, after the runtime is up) and has two
    steps, both required before ``/v1/hybrid/embeddings`` answers:

    1. the parity receipt: the retired hybrid service's encode shape and the
       local ``/v1/embeddings`` encode shape, on the same in-process model,
       give identical dense vectors and identical sparse weights
       (``validate_hybrid_parity_receipt``);
    2. the route check: the probe is encoded through the provider call both
       embedding routes use, once per route, the two responses are built by
       the routes' own response builders, and the hybrid dense vectors must
       equal the ``/v1/embeddings`` dense vectors exactly while every sparse
       vector is well formed.

    A cancelled caller cannot cancel the underlying task or cause a second GPU
    probe to start; later callers receive the same cached outcome.  A failure
    is logged as a fixed reason code and an exception class only.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    status: str = "not_measured"
    receipt: dict[str, object] | None = None
    receipt_sha256: str | None = None
    failure_reason: str | None = None

    async def measure_once(self, *, runtime: _Runtime | None, settings: QueryPathSettings) -> None:
        async with self.lock:
            if self.task is None:
                self.status = "measuring"
                self.task = asyncio.create_task(self._measure(runtime=runtime, settings=settings))
            task = self.task
        await asyncio.shield(task)

    async def _measure(self, *, runtime: _Runtime | None, settings: QueryPathSettings) -> None:
        try:
            if runtime is None or runtime.embedder is None or getattr(runtime.readiness(), "status", None) != "ready":
                raise _HybridSelfCheckFailed("runtime_unavailable")
            measure = getattr(runtime.embedder, "measure_existing_hybrid_parity", None)
            if not callable(measure):
                raise _HybridSelfCheckFailed("parity_measurement_unavailable")
            result = await measure(HYBRID_PARITY_PROBE_TEXTS)
            if not isinstance(result, HybridParityReceipt):
                raise _HybridSelfCheckFailed("parity_result_invalid")
            receipt = {**result.payload(settings), "measured_at": _measurement_timestamp()}
            if not validate_hybrid_parity_receipt(settings, receipt):
                raise _HybridSelfCheckFailed("parity_contract_mismatch")
            await _verify_hybrid_route_outputs(runtime, settings)
            canonical = _canonical_json(receipt)
            self.receipt = receipt
            self.receipt_sha256 = hashlib.sha256(canonical).hexdigest()
            self.status = "available"
            print(json.dumps({"hybrid_self_check": "passed", "receipt_sha256": self.receipt_sha256}), flush=True)
        except Exception as error:
            # The exception text could contain model or environment details,
            # so only a fixed reason code and the class reach the log.  The
            # probe strings are fixed public text; no request text exists here.
            reason = error.reason if isinstance(error, _HybridSelfCheckFailed) else "parity_measurement_error"
            self.failure_reason = reason
            emit_gpu_metric(route_label="hybrid_self_check", refusal_reason=reason, outcome="failure")
            _LOG.warning(
                "hybrid self-check failed reason=%s error_class=%s; /v1/hybrid/embeddings stays 503",
                reason, type(error).__name__,
            )
            self.status = "unavailable"

    def response_payload(self) -> dict[str, object]:
        if self.status == "available" and self.receipt is not None and self.receipt_sha256 is not None:
            return {
                "status": "available",
                "receipt": self.receipt,
                "receipt_sha256": self.receipt_sha256,
            }
        return {"status": self.status if self.status == "measuring" else "unavailable"}


async def _verify_hybrid_route_outputs(runtime: _Runtime, settings: QueryPathSettings) -> None:
    """Step 2 of the self-check: the two routes' outputs for one fixed probe agree.

    Raises ``_HybridSelfCheckFailed`` with a fixed reason code.  Nothing the
    model returns is logged or kept.
    """

    embedder = runtime.embedder
    if embedder is None:
        raise _HybridSelfCheckFailed("runtime_unavailable")
    probe = HYBRID_PARITY_PROBE_TEXTS
    dense_payload = _dense_embedding_response(await embedder.embed_queries(probe))
    try:
        hybrid_payload = _hybrid_embedding_response(
            await embedder.embed_queries(probe), model_revision=settings.index_embedding_revision,
        )
    except HTTPException:
        raise _HybridSelfCheckFailed("hybrid_revision_unavailable") from None
    dense_rows = dense_payload["data"]
    hybrid_rows = hybrid_payload["data"]
    if not isinstance(dense_rows, list) or not isinstance(hybrid_rows, list) or not (len(dense_rows) == len(hybrid_rows) == len(probe)):
        raise _HybridSelfCheckFailed("route_output_count_mismatch")
    for dense_row, hybrid_row in zip(dense_rows, hybrid_rows, strict=True):
        dense = dense_row["embedding"]
        if not dense or any(not math.isfinite(value) for value in dense):
            raise _HybridSelfCheckFailed("dense_output_invalid")
        if hybrid_row["embedding"] != dense:
            raise _HybridSelfCheckFailed("hybrid_dense_differs_from_embeddings_route")
        if not _sparse_output_is_valid(hybrid_row["sparse_embedding"]):
            raise _HybridSelfCheckFailed("sparse_output_invalid")


def _sparse_output_is_valid(sparse: object) -> bool:
    """Non-empty, strictly increasing non-negative token ids with finite non-negative weights."""

    if not isinstance(sparse, dict):
        return False
    indices, values = sparse.get("indices"), sparse.get("values")
    if not isinstance(indices, list) or not isinstance(values, list) or not indices or len(indices) != len(values):
        return False
    if any(isinstance(index, bool) or not isinstance(index, int) or index < 0 for index in indices):
        return False
    if any(later <= earlier for earlier, later in zip(indices, indices[1:])):
        return False
    return all(
        not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0
        for value in values
    )


async def _run_startup_hybrid_self_check(application: FastAPI) -> None:
    """Enable ``/v1/hybrid/embeddings`` at container start, with no manual call.

    Never raises: a failure or an overrun leaves hybrid at 503 and every other
    route unaffected.
    """

    cache = cast(_HybridParityCache, application.state.hybrid_parity)
    try:
        async with asyncio.timeout(HYBRID_STARTUP_SELF_CHECK_TIMEOUT_SECONDS):
            await cache.measure_once(runtime=application.state.runtime, settings=application.state.settings)
    except TimeoutError:
        emit_gpu_metric(route_label="hybrid_self_check", refusal_reason="timeout", outcome="failure")
        _LOG.warning(
            "hybrid self-check did not finish within %s s at startup reason=timeout; "
            "/v1/hybrid/embeddings stays 503 until it completes",
            HYBRID_STARTUP_SELF_CHECK_TIMEOUT_SECONDS,
        )


def create_app(
    *,
    runtime: _Runtime | None = None,
    settings: QueryPathSettings | None = None,
    sglang_client: httpx.AsyncClient | None = None,
    runtime_factory: Callable[[], _StartableRuntime] | None = None,
    guard_processor: Callable[[], str] | None = None,
) -> FastAPI:
    """Create the private query model HTTP application.

    ``runtime`` is normally installed by C's lifecycle before serving starts.
    Tests may inject it directly.  An injected SGLang client is never closed by
    this app; the default client is closed during lifespan shutdown.
    """

    @asynccontextmanager
    async def _lifespan(application: FastAPI):
        owned_runtime: _StartableRuntime | None = None
        if application.state.runtime is None and runtime_factory is not None:
            owned_runtime = runtime_factory()
            await owned_runtime.start()
            application.state.runtime = owned_runtime
            # The serving process owns its runtime only here; uvicorn binds the
            # port after this returns, so the first request already sees the
            # self-check's outcome.  No manual /internal/hybrid-parity call.
            await _run_startup_hybrid_self_check(application)
            mark("hybrid_self_check_done")
        if application.state.sglang_client is None:
            # Plan 2026-11-11: httpx's default pool (100 connections, 20 kept
            # alive) was a hidden queue above 100 concurrent chats; the pool now
            # holds every input the container admits.
            pool = application.state.settings.max_inputs
            application.state.sglang_client = httpx.AsyncClient(
                base_url="http://127.0.0.1:8000",
                timeout=httpx.Timeout(application.state.settings.llm_timeout_seconds),
                limits=httpx.Limits(
                    max_connections=pool,
                    max_keepalive_connections=pool,
                    keepalive_expiry=application.state.settings.sglang_client_keepalive_seconds,
                ),
            )
        try:
            yield
        finally:
            client = application.state.sglang_client
            if application.state.owns_sglang_client and client is not None:
                await client.aclose()
            application.state.sglang_client = None
            if owned_runtime is not None:
                try:
                    await owned_runtime.aclose()
                finally:
                    application.state.runtime = None

    app = FastAPI(
        title="RAG local query models",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.runtime = runtime
    app.state.settings = settings or QueryPathSettings()
    app.state.vision_wire_diagnostic = VisionWireDiagnostic(app.state.settings.vision_wire_diagnostic_request_id)
    app.state.hybrid_parity = _HybridParityCache()
    app.state.sglang_client = sglang_client
    app.state.owns_sglang_client = sglang_client is None
    # The serialized built-in no-repeat processor; tests inject a stand-in.
    app.state.guard_processor = guard_processor or no_repeat_ngram_processor
    app.state.admission_tokens = asyncio.Queue(maxsize=app.state.settings.max_inputs)
    for _ in range(app.state.settings.max_inputs):
        app.state.admission_tokens.put_nowait(object())
    app.state.http_admission_refusals = 0
    app.state.metrics_scrape_lock = asyncio.Lock()

    @app.middleware("http")
    async def _bound_request_lifetime(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        """Apply the server admission and whole-request budget before model work.

        A streaming response retains its token until its iterator closes.  This
        avoids treating SSE headers as completion and admitting unbounded live
        generations despite the configured Modal target concurrency.
        """

        if request.url.path == METRICS_PATH:
            # A scrape must still answer when every admission token is held --
            # saturation is exactly when it is needed.  The handler bounds
            # itself with its own single-scrape lock and deadline instead.
            return await call_next(request)
        # Modal's authenticated function proxy has already verified the caller
        # (module docstring), so the two correlation headers are trusted here
        # as opaque ids only, after validation; nothing else of the request is
        # read for telemetry.
        started = time.perf_counter()
        telemetry = GpuRequestTelemetry()
        request_id = safe_request_id(request.headers.get("x-request-id"))
        trace_id = trace_id_from_traceparent(request.headers.get("traceparent"))
        route_label = _ROUTE_LABELS.get(request.url.path, "unmatched")

        def log_request(status_code: int, *, refusal_reason: str | None = None) -> None:
            reason = refusal_reason or telemetry.refusal_reason
            if reason is None and status_code >= 400:
                reason = _STATUS_REASONS.get(status_code, "http_error")
            emit_gpu_metric(
                route_label=route_label,
                http_status=status_code,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                outcome="success" if status_code < 400 and reason is None else ("cancelled" if reason == "cancelled" else "failure"),
                **{
                    key: value
                    for key, value in (
                        ("request_id", request_id),
                        ("trace_id", trace_id),
                        ("queue_wait_ms", telemetry.queue_wait_ms),
                        ("batch_size", telemetry.batch_size),
                        ("prompt_tokens", telemetry.prompt_tokens),
                        ("completion_tokens", telemetry.completion_tokens),
                        ("cached_tokens", telemetry.cached_tokens),
                        ("refusal_reason", reason),
                    )
                    if value is not None
                },
            )

        with gpu_request_scope(telemetry, request_id=request_id, trace_id=trace_id):
            try:
                token = request.app.state.admission_tokens.get_nowait()
            except asyncio.QueueEmpty:
                request.app.state.http_admission_refusals += 1
                log_request(503, refusal_reason="admission_full")
                return JSONResponse(
                    {"detail": "local query capacity is temporarily unavailable"},
                    status_code=503,
                    # Plan 2026-11-10: backpressure from a healthy server, so the
                    # gateway's circuit breaker does not count it as a failure.
                    headers={"Retry-After": "1", "X-RAG-Refusal": "admission_full"},
                )
            release_token = True
            try:
                deadline = asyncio.get_running_loop().time() + request.app.state.settings.end_to_end_timeout_seconds
                try:
                    async with asyncio.timeout_at(deadline):
                        response = await call_next(request)
                except TimeoutError:
                    log_request(504, refusal_reason="timeout")
                    return JSONResponse({"detail": "query request timed out"}, status_code=504)
                iterator = getattr(response, "body_iterator", None)
                if iterator is not None:
                    status_code = response.status_code
                    response.body_iterator = _bounded_response_iterator(
                        iterator,
                        deadline=deadline,
                        token=token,
                        tokens=request.app.state.admission_tokens,
                        on_close=lambda timed_out: log_request(
                            status_code, refusal_reason="timeout" if timed_out else None
                        ),
                    )
                    release_token = False
                else:
                    log_request(response.status_code)
                return response
            except asyncio.CancelledError:
                log_request(499, refusal_reason="cancelled")
                raise
            except BaseException:
                log_request(500, refusal_reason="other")
                raise
            finally:
                if release_token:
                    request.app.state.admission_tokens.put_nowait(token)

    @app.get("/health")
    async def health() -> dict[str, str]:
        # This endpoint proves only that the private HTTP process is alive.
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        runtime_value = _runtime_or_none(request)
        if runtime_value is None:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        try:
            readiness = runtime_value.readiness()
            payload = _safe_readiness_payload(readiness)
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        status = 200 if payload.get("status") == "ready" and runtime_value.embedder and runtime_value.reranker else 503
        return JSONResponse(payload, status_code=status)

    @app.get(METRICS_PATH)
    async def metrics(request: Request) -> Response:
        """Prometheus text: allowlisted SGLang series plus the wrapper's own.

        No request content, model output, path, or identifier reaches a label:
        relayed SGLang samples pass a closed family/label allowlist and every
        wrapper series has a closed label vocabulary.
        """

        lock = cast(asyncio.Lock, request.app.state.metrics_scrape_lock)
        if lock.locked():
            return PlainTextResponse("scrape in progress\n", status_code=503, headers={"Retry-After": "1"})
        async with lock:
            try:
                async with asyncio.timeout(METRICS_SCRAPE_TIMEOUT_SECONDS):
                    body = await _render_metrics(request)
            except TimeoutError:
                return PlainTextResponse("metrics scrape timed out\n", status_code=503)
        return Response(content=body, media_type=PROMETHEUS_TEXT_CONTENT_TYPE)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> JSONResponse:
        body = await _read_json_body(request, MAX_MODEL_REQUEST_BYTES)
        _require_model(body, DENSE_EMBEDDING_MODEL)
        texts = _embedding_inputs(body, max_inputs=request.app.state.settings.max_inputs)
        runtime_value = _require_runtime(request, "embedder")
        embeddings = await _call_provider(runtime_value.embedder.embed_queries, texts)
        return JSONResponse(_dense_embedding_response(embeddings))

    @app.post("/v1/hybrid/embeddings")
    async def hybrid_embeddings(request: Request) -> JSONResponse:
        if not _hybrid_serving_ready(request):
            raise HTTPException(status_code=503, detail="hybrid embedding readiness is unavailable")
        body = await _read_json_body(request, MAX_MODEL_REQUEST_BYTES)
        _require_model(body, HYBRID_EMBEDDING_MODEL)
        texts = _embedding_inputs(body, max_inputs=request.app.state.settings.max_inputs)
        runtime_value = _require_runtime(request, "embedder")
        embeddings = await _call_provider(runtime_value.embedder.embed_queries, texts)
        return JSONResponse(
            _hybrid_embedding_response(
                embeddings,
                model_revision=cast(QueryPathSettings, request.app.state.settings).index_embedding_revision,
            )
        )

    @app.post("/internal/hybrid-parity")
    async def measure_hybrid_parity(request: Request) -> JSONResponse:
        """Measure fixed synthetic hybrid parity once on the loaded BGE object.

        The serving process already runs this self-check at startup (lifespan),
        so this endpoint normally just returns the cached outcome; it is kept
        for an injected runtime and for operators reading the receipt.
        The enclosing Modal function proxy authenticates this private endpoint.
        Callers cannot supply probe text, model names, vectors, or collection
        settings. The server enables hybrid only after this process produces a
        receipt accepted by the immutable model-contract validator. The local
        backend separately pins the authenticated receipt SHA it consumes.
        """

        await _require_empty_body(request)
        cache = cast(_HybridParityCache, request.app.state.hybrid_parity)
        try:
            await cache.measure_once(
                runtime=_runtime_or_none(request),
                settings=cast(QueryPathSettings, request.app.state.settings),
            )
        except asyncio.CancelledError:
            raise
        payload = cache.response_payload()
        return JSONResponse(payload, status_code=200 if payload["status"] == "available" else 503)

    @app.get("/internal/hybrid-parity")
    async def hybrid_parity_status(request: Request) -> JSONResponse:
        """Return the one cached, safe parity receipt without rerunning BGE."""

        cache = cast(_HybridParityCache, request.app.state.hybrid_parity)
        payload = cache.response_payload()
        return JSONResponse(payload, status_code=200 if payload["status"] == "available" else 503)

    @app.post("/v1/rerank")
    async def rerank(request: Request) -> JSONResponse:
        body = await _read_json_body(request, MAX_MODEL_REQUEST_BYTES)
        _require_model(body, RERANKER_MODEL)
        if "groups" in body:
            return await _rerank_groups(request, body)
        query = _text(body.get("query"), field="query")
        documents = _text_sequence(body.get("documents"), field="documents", maximum=request.app.state.settings.rerank_top_k_in)
        runtime_value = _require_runtime(request, "reranker")
        # The HTTP contract deliberately returns all scores in original order.
        # Backend composition separately retains its server-owned top five.
        results = await _call_provider(runtime_value.reranker.score_all, query, documents)
        return JSONResponse(_rerank_response(results, model_revision=getattr(runtime_value, "reranker_revision", None)))

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        body = await _read_json_body(request, MAX_CHAT_REQUEST_BYTES)
        stream = await _validate_chat_payload(body, max_new_tokens=request.app.state.settings.max_new_tokens)
        _apply_decoding_guard(body, settings=request.app.state.settings, processor=request.app.state.guard_processor)
        from .vision_contract import consolidate_system_messages
        try:
            body["messages"] = consolidate_system_messages(body["messages"])
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
        settings = request.app.state.settings
        if not _has_chat_image(body) and _serialized_size(body) > max_non_image_chat_bytes(settings):
            raise HTTPException(status_code=413, detail="chat request exceeds the non-image limit")
        _require_runtime(request, "embedder")  # Do not proxy chat while the co-resident runtime is unavailable.
        client = cast(httpx.AsyncClient | None, request.app.state.sglang_client)
        if client is None:
            raise HTTPException(status_code=503, detail="local generation readiness is unavailable")
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        # Synchronous one-shot observation; sends the exact same immutable bytes below.
        request.app.state.vision_wire_diagnostic.observe(body, payload)
        try:
            async with asyncio.timeout(request.app.state.settings.llm_timeout_seconds):
                upstream = await client.send(
                    client.build_request(
                        "POST", "/v1/chat/completions", content=payload,
                        headers={"content-type": "application/json"},
                    ),
                    stream=True,
                )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # No byte reached SGLang: the caller may safely requeue (2026-11-29).
            raise HTTPException(
                status_code=503, detail="local generation is unavailable",
                headers={"Retry-After": "1", "X-RAG-Refusal": SGLANG_NOT_REACHED},
            ) from None
        except (TimeoutError, httpx.HTTPError):
            raise HTTPException(status_code=503, detail="local generation is unavailable") from None
        if 400 <= upstream.status_code < 500:
            # SGLang refused this request itself (for example a prompt longer
            # than the context window).  It is final: a retry gets the same
            # answer, so it must not look like an unavailable model (503).
            await upstream.aclose()
            raise HTTPException(status_code=400, detail="local generation rejected the request")
        if upstream.status_code < 200 or upstream.status_code >= 300:
            await upstream.aclose()
            raise HTTPException(status_code=503, detail="local generation is unavailable")
        media_type = upstream.headers.get("content-type", "application/json")
        if stream:
            return StreamingResponse(
                _forward_stream(upstream, request.app.state.settings.llm_timeout_seconds),
                status_code=upstream.status_code,
                media_type=media_type,
            )
        try:
            async with asyncio.timeout(request.app.state.settings.llm_timeout_seconds):
                content = await upstream.aread()
        except (TimeoutError, httpx.HTTPError):
            await upstream.aclose()
            raise HTTPException(status_code=503, detail="local generation is unavailable") from None
        finally:
            await upstream.aclose()
        _record_usage(content)
        return Response(content=content, status_code=upstream.status_code, media_type=media_type)

    return app


def main() -> None:
    """Start the one-worker, private local-query service inside Modal."""

    mark("http_server_imported")
    settings = QueryPathSettings.from_env()
    # Under ``python -m`` this module's logger is ``__main__``; its lines become
    # the same safe JSON as every ``gpu_request`` line (never message text).
    configure_gpu_json_logging(
        environment=os.environ.get(OBSERVABILITY_ENVIRONMENT_VARIABLE, "production"),
        logger_names=(_LOG.name,),
    )
    app = create_app(
        settings=settings,
        runtime_factory=lambda: QueryRuntime(
            settings=settings,
            paths=default_query_model_paths(),
            port=8000,
        ),
    )
    uvicorn.run(app, host="0.0.0.0", port=8080, workers=settings.uvicorn_workers)


async def _render_metrics(request: Request) -> bytes:
    """Assemble one scrape.  Each source fails independently and silently."""

    settings = cast(QueryPathSettings, request.app.state.settings)
    sglang_text = await _scrape_sglang_metrics(cast(httpx.AsyncClient | None, request.app.state.sglang_client))
    relay = filter_sglang_exposition(sglang_text) if sglang_text is not None else None
    tokens = cast(asyncio.Queue, request.app.state.admission_tokens)
    samples = [
        WrapperSample("rag_query_sglang_metrics_up", 1 if relay is not None else 0),
        WrapperSample("rag_query_http_admission_capacity", settings.max_inputs),
        WrapperSample("rag_query_http_admission_in_use", max(0, settings.max_inputs - tokens.qsize())),
        WrapperSample(
            "rag_query_refusals_total", request.app.state.http_admission_refusals, (("stage", "http_admission"),),
        ),
        WrapperSample("rag_query_local_gpu_semaphore_limit", settings.gpu_semaphore),
        WrapperSample("rag_query_local_gpu_queue_waiting_limit", settings.max_queue_depth),
        WrapperSample("rag_query_configured_max_running_requests", settings.sglang_max_running_requests),
    ]
    if relay is not None:
        samples.append(WrapperSample("rag_query_sglang_relay_rejected_samples", relay.rejected_samples))
    runtime_value = _runtime_or_none(request)
    snapshot_method = getattr(runtime_value, "observability_snapshot", None)
    snapshot = None
    if callable(snapshot_method):
        try:
            snapshot = snapshot_method()
        except Exception:  # noqa: BLE001 - observability must never fail a scrape
            snapshot = None
    samples.append(WrapperSample("rag_query_runtime_ready", 1 if snapshot is not None and snapshot.ready else 0))
    if snapshot is not None:
        samples.extend(_runtime_samples(snapshot, settings))
    attribution_method = getattr(runtime_value, "gpu_memory_attribution", None)
    if callable(attribution_method):
        try:
            attribution = await asyncio.to_thread(attribution_method)
        except Exception:  # noqa: BLE001 - observability must never fail a scrape
            attribution = None
        if attribution is not None:
            samples.extend(_attribution_samples(attribution))
    allocator = wrapper_cuda_allocator_bytes()
    if allocator is not None:
        samples.append(WrapperSample("rag_query_wrapper_cuda_allocator_bytes", allocator[0], (("kind", "allocated"),)))
        samples.append(WrapperSample("rag_query_wrapper_cuda_allocator_bytes", allocator[1], (("kind", "reserved"),)))
    lines = [*render_wrapper_series(samples), *(relay.lines if relay is not None else ())]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _runtime_samples(snapshot: Any, settings: QueryPathSettings) -> list[WrapperSample]:
    samples: list[WrapperSample] = []
    occupancy = snapshot.occupancy
    if occupancy is not None:
        samples.extend((
            WrapperSample("rag_query_local_gpu_semaphore_in_use", occupancy.semaphore_in_use),
            WrapperSample("rag_query_local_gpu_queue_waiting", occupancy.waiting),
            WrapperSample("rag_query_refusals_total", occupancy.refusals_total, (("stage", "local_gpu_queue"),)),
        ))
    kv = snapshot.kv
    samples.append(WrapperSample("rag_query_kv_dtype_resolution", 1, (("basis", kv.basis),)))
    for name, value in (
        ("rag_query_kv_values_per_token", kv.values_per_token),
        ("rag_query_kv_element_bytes", kv.element_bytes),
        ("rag_query_kv_bytes_per_token", kv.kv_bytes_per_token),
        ("rag_query_kv_pool_tokens_at_startup", kv.kv_pool_tokens),
        ("rag_query_sglang_effective_max_running_requests", snapshot.sglang_startup.effective_max_running_requests),
    ):
        if value is not None:
            samples.append(WrapperSample(name, value))
    if kv.kv_pool_tokens is not None:
        samples.append(WrapperSample(
            "rag_query_kv_pool_requests_at_context_length", kv.kv_pool_tokens // settings.sglang_context_length,
        ))
        projection = settings.kv_guard_would_refuse(
            kv_pool_tokens=kv.kv_pool_tokens, peak_context_tokens=settings.sglang_context_length,
        )
        if projection is not None:
            samples.append(WrapperSample(
                "rag_query_kv_guard_projection", 1 if projection else 0, (("assumed_peak", "context_length"),),
            ))
    for model, module in (("bge_m3", snapshot.embedding_module), ("bge_reranker_v2_m3", snapshot.reranker_module)):
        resident = module_cuda_resident_bytes(module) if module is not None else None
        if resident is not None:
            samples.append(WrapperSample("rag_query_model_resident_weight_bytes", resident, (("model", model),)))
    return samples


def _attribution_samples(attribution: Any) -> list[WrapperSample]:
    samples: list[WrapperSample] = []
    if attribution.device_used_bytes is not None:
        samples.append(WrapperSample("rag_query_gpu_device_memory_bytes", attribution.device_used_bytes, (("kind", "used"),)))
    if attribution.device_total_bytes is not None:
        samples.append(WrapperSample("rag_query_gpu_device_memory_bytes", attribution.device_total_bytes, (("kind", "total"),)))
    samples.append(WrapperSample("rag_query_gpu_process_attribution_available", 1 if attribution.processes_listed else 0))
    for owner, used in (attribution.by_owner or {}).items():
        samples.append(WrapperSample("rag_query_gpu_process_memory_bytes", used, (("owner", owner),)))
    return samples


async def _scrape_sglang_metrics(client: httpx.AsyncClient | None) -> str | None:
    """Read SGLang's loopback ``/metrics`` with a size cap and a short deadline."""

    if client is None:
        return None
    try:
        async with asyncio.timeout(SGLANG_METRICS_TIMEOUT_SECONDS):
            async with client.stream("GET", METRICS_PATH, timeout=SGLANG_METRICS_TIMEOUT_SECONDS) as upstream:
                if upstream.status_code != 200:
                    return None
                chunks: list[bytes] = []
                size = 0
                async for chunk in upstream.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_SGLANG_METRICS_BYTES:
                        return None
                    chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    except (TimeoutError, httpx.HTTPError, UnicodeDecodeError):
        return None


def _record_usage(content: bytes) -> None:
    """Copy a completion's token counts onto this request's ``gpu_request`` line.

    Reads only the integer ``usage`` counts; a body without them, or one that
    is not JSON, records nothing.  Never fails the request.
    """

    telemetry = current_request_telemetry()
    if telemetry is None:
        return
    try:
        usage = json.loads(content).get("usage") or {}
    except (ValueError, AttributeError):
        return
    if not isinstance(usage, dict):
        return
    details = usage.get("prompt_tokens_details")
    counts = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "cached_tokens": details.get("cached_tokens") if isinstance(details, dict) else None,
    }
    for name, value in counts.items():
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            setattr(telemetry, name, value)


async def _forward_stream(upstream: httpx.Response, timeout_seconds: float):
    """Forward SSE bytes without buffering model output.

    Once response headers have been sent, an HTTP 504 cannot be represented.
    Emit the one safe, machine-readable SSE error before closing instead, so
    the signed consumer records an uncertain timeout rather than treating EOF
    as a malformed provider completion.
    """

    try:
        async with asyncio.timeout(timeout_seconds):
            async for chunk in upstream.aiter_raw():
                if chunk:
                    yield chunk
    except TimeoutError:
        yield _STREAM_TIMEOUT_ERROR_EVENT
    finally:
        await upstream.aclose()


async def _bounded_response_iterator(
    iterator: Any,
    *,
    deadline: float,
    token: object,
    tokens: asyncio.Queue[object],
    on_close: Callable[[bool], None] | None = None,
):
    """Keep admission until a streaming response actually terminates.

    ``on_close`` gets whether the response ended on its deadline, once, when
    the body really ends (the request's telemetry line).
    """

    timeout_event_seen = False
    try:
        try:
            async with asyncio.timeout_at(deadline):
                async for chunk in iterator:
                    timeout_event_seen = timeout_event_seen or chunk == _STREAM_TIMEOUT_ERROR_EVENT
                    yield chunk
        except TimeoutError:
            # Headers may already be sent for SSE, so a 504 cannot be rendered
            # safely. Preserve the same terminal transport meaning as the
            # inner SGLang timeout; never make a timeout look like clean EOF.
            if not timeout_event_seen:
                timeout_event_seen = True
                yield _STREAM_TIMEOUT_ERROR_EVENT
    finally:
        tokens.put_nowait(token)
        if on_close is not None:
            on_close(timeout_event_seen)


async def _read_json_body(request: Request, maximum: int) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > maximum:
                raise HTTPException(status_code=413, detail="request body is too large")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content length") from None
    chunks: list[bytes] = []
    size = 0
    try:
        async with asyncio.timeout(request.app.state.settings.body_read_timeout_seconds):
            async for chunk in request.stream():
                size += len(chunk)
                if size > maximum:
                    raise HTTPException(status_code=413, detail="request body is too large")
                chunks.append(chunk)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="request body timed out") from None
    try:
        value = json.loads(b"".join(chunks))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="request body must be JSON") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="request body must be an object")
    return value


async def _require_empty_body(request: Request) -> None:
    """Reject caller-controlled parity input instead of quietly ignoring it."""

    content_length = request.headers.get("content-length")
    if content_length not in (None, "0"):
        raise HTTPException(status_code=400, detail="this endpoint does not accept a request body")
    try:
        async with asyncio.timeout(request.app.state.settings.body_read_timeout_seconds):
            async for chunk in request.stream():
                if chunk:
                    raise HTTPException(status_code=400, detail="this endpoint does not accept a request body")
    except TimeoutError:
        raise HTTPException(status_code=408, detail="request body timed out") from None


def _runtime_or_none(request: Request) -> _Runtime | None:
    value = getattr(request.app.state, "runtime", None)
    return value if value is not None else None


def _require_runtime(request: Request, provider: str) -> _Runtime:
    runtime = _runtime_or_none(request)
    if runtime is None or getattr(runtime, provider, None) is None:
        raise HTTPException(status_code=503, detail="local query runtime is unavailable")
    try:
        if getattr(runtime.readiness(), "status", None) != "ready":
            raise HTTPException(status_code=503, detail="local query runtime is unavailable")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="local query runtime is unavailable") from None
    return runtime


def _hybrid_serving_ready(request: Request) -> bool:
    """Require current-process measured evidence, never a stale prior receipt."""

    cache = cast(_HybridParityCache, request.app.state.hybrid_parity)
    settings = cast(QueryPathSettings, request.app.state.settings)
    if cache.status != "available" or cache.receipt is None or cache.receipt_sha256 is None:
        return False
    return validate_hybrid_parity_receipt(settings, cache.receipt)


async def _call_provider(function: Callable[..., Awaitable[Any]], *args: object) -> Any:
    try:
        return await function(*args)
    except QueryAdmissionRejected:
        _note_refusal("executor_full")
        raise HTTPException(
            status_code=503,
            detail="local query capacity is temporarily unavailable",
            headers={"Retry-After": "1"},
        ) from None
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    except RuntimeError as error:
        # No exception message, request text, model output, or payload reaches
        # logs or the caller: only the class and a reason from a fixed
        # vocabulary (2026-11-09: the class alone could not tell a tokenizer
        # race from a CUDA fault under the 2026-11-08 load test).
        reason = provider_failure_reason(error)
        _note_refusal(reason)
        _LOG.warning(
            "local query provider unavailable error_class=%s reason=%s",
            type(error).__name__, reason,
        )
        raise HTTPException(status_code=503, detail="local model execution is unavailable") from None


def _note_refusal(reason: str) -> None:
    """Name this request's refusal for its ``gpu_request`` line (a fixed code)."""

    telemetry = current_request_telemetry()
    if telemetry is not None:
        telemetry.refusal_reason = reason


ProviderFailureReason = Literal["already_borrowed", "cuda_oom", "cuda_error", "other"]

# Library failure messages (Hugging Face tokenizers, PyTorch), never student
# text: the first match names the reason.
_PROVIDER_FAILURE_MARKERS: tuple[tuple[str, ProviderFailureReason], ...] = (
    ("already borrowed", "already_borrowed"),
    ("out of memory", "cuda_oom"),
    ("cuda", "cuda_error"),
)


def provider_failure_reason(error: BaseException) -> ProviderFailureReason:
    """A fixed reason code for a local model failure; the message itself is never logged."""

    message = str(error).lower()
    for marker, reason in _PROVIDER_FAILURE_MARKERS:
        if marker in message:
            return reason
    return "other"


def _canonical_json(value: dict[str, object]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _measurement_timestamp() -> str:
    """Return auditable process-local measurement time without request data."""

    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _require_model(body: dict[str, Any], expected: str) -> None:
    value = body.get("model", expected)
    if value != expected:
        raise HTTPException(status_code=400, detail="unsupported model")


def _embedding_inputs(body: dict[str, Any], *, max_inputs: int) -> tuple[str, ...]:
    value = body.get("input")
    if isinstance(value, str):
        return (_text(value, field="input"),)
    return _text_sequence(value, field="input", maximum=max_inputs)


def _text_sequence(value: object, *, field: str, maximum: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > maximum:
        raise HTTPException(status_code=400, detail=f"{field} must contain 1..{maximum} text values")
    return tuple(_text(item, field=field) for item in value)


def _text(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"{field} must be nonempty text")
    return value


def _dense_embedding_response(embeddings: Sequence[QueryEmbedding]) -> dict[str, object]:
    return {
        "object": "list",
        "model": DENSE_EMBEDDING_MODEL,
        "data": [
            {"object": "embedding", "index": index, "embedding": list(embedding.dense)}
            for index, embedding in enumerate(embeddings)
        ],
    }


def _hybrid_embedding_response(
    embeddings: Sequence[QueryEmbedding], *, model_revision: str | None,
) -> dict[str, object]:
    """Return the pinned provenance required by the existing signed client."""

    if not isinstance(model_revision, str) or not re.fullmatch(r"[0-9a-f]{40}", model_revision):
        raise HTTPException(status_code=503, detail="local hybrid embedding provenance is unavailable")
    return {
        "object": "list",
        "model": HYBRID_EMBEDDING_MODEL,
        "model_revision": model_revision,
        "data": [
            {
                "object": "embedding",
                "index": index,
                "embedding": list(embedding.dense),
                "sparse_embedding": {"indices": list(embedding.sparse.indices), "values": list(embedding.sparse.values)},
            }
            for index, embedding in enumerate(embeddings)
        ],
    }


async def _rerank_groups(request: Request, body: Mapping[str, object]) -> JSONResponse:
    """Several ``{query, documents}`` groups scored together (plan 2026-11-11).

    Each group is validated exactly as a single request and submitted to the
    rerank lane at once, so they share one model call (the lane already merges
    concurrent requests).  If any group fails, the whole request answers with
    that group's error and the client re-sends the groups one by one, so every
    error behaves as it did with separate requests.
    """

    settings = request.app.state.settings
    groups = body.get("groups")
    if "query" in body or not isinstance(groups, list) or not 1 <= len(groups) <= settings.rerank_max_groups:
        raise HTTPException(status_code=400, detail=f"groups must contain 1..{settings.rerank_max_groups} items")
    parsed: list[tuple[str, tuple[str, ...]]] = []
    for group in groups:
        if not isinstance(group, Mapping):
            raise HTTPException(status_code=400, detail="each group must be an object")
        parsed.append((
            _text(group.get("query"), field="query"),
            _text_sequence(group.get("documents"), field="documents", maximum=settings.rerank_top_k_in),
        ))
    runtime_value = _require_runtime(request, "reranker")
    outcomes = await asyncio.gather(
        *(_call_provider(runtime_value.reranker.score_all, query, documents) for query, documents in parsed),
        return_exceptions=True,
    )
    failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    if failures:
        # The first HTTP error by status severity: a 503 (retryable) wins over a 400.
        http_errors = [error for error in failures if isinstance(error, HTTPException)]
        if len(http_errors) != len(failures):
            raise next(error for error in failures if not isinstance(error, HTTPException))
        raise max(http_errors, key=lambda error: error.status_code)
    revision = getattr(runtime_value, "reranker_revision", None)
    responses = [_rerank_response(results, model_revision=revision) for results in outcomes]  # type: ignore[arg-type]
    payload: dict[str, object] = {"object": "list", "model": RERANKER_MODEL,
                                  "groups": [{"data": response["data"]} for response in responses]}
    if "model_revision" in responses[0]:
        payload["model_revision"] = responses[0]["model_revision"]
    return JSONResponse(payload)


def _rerank_response(results: Sequence[RerankResult], *, model_revision: str | None = None) -> dict[str, object]:
    expected = tuple(range(len(results)))
    if tuple(result.index for result in results) != expected or any(not math.isfinite(result.score) for result in results):
        raise HTTPException(status_code=503, detail="local reranker returned an invalid score contract")
    response: dict[str, object] = {
        "object": "list",
        "model": RERANKER_MODEL,
        "data": [{"index": result.index, "relevance_score": result.score} for result in results],
    }
    # Old in-memory/legacy runtimes remain readable. Capture callers require
    # this only when the co-resident runtime verified it at startup.
    if isinstance(model_revision, str) and re.fullmatch(r"[0-9a-f]{40}", model_revision):
        response["model_revision"] = model_revision
    return response


def _safe_readiness_payload(value: object) -> dict[str, object]:
    raw = asdict(value) if hasattr(value, "__dataclass_fields__") else {}
    allowed = {
        "status", "queue_depth", "configured_max_inputs", "configured_sglang_running_requests",
        "kv_pool_tokens", "kv_bytes_per_token", "gpu_free_bytes_after_load", "resolved_kv_cache_dtype", "cold_start_seconds",
    }
    return {key: raw[key] for key in allowed if key in raw and _safe_readiness_value(raw[key])}


def _safe_readiness_value(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (str, int, bool))


#: Request fields only this server may set (2026-11-08).  SGLang deserializes
#: a ``custom_logit_processor`` string with dill, i.e. runs it, so a client
#: value is refused before it can reach the model process; the one allowlisted
#: decoding guard is injected by the server itself.
SERVER_ONLY_CHAT_FIELDS = frozenset({"custom_logit_processor", "custom_params"})


#: The decoding guards a client may name; the server builds the processor.
DECODING_GUARDS = frozenset({"raven_no_repeat_ngram_v1"})


@functools.lru_cache(maxsize=1)
def no_repeat_ngram_processor() -> str:
    """SGLang's built-in no-repeat n-gram processor, serialized once (v0.5.19)."""

    from sglang.srt.sampling.custom_logit_processor import DeepseekOCRNoRepeatNGramLogitProcessor

    return DeepseekOCRNoRepeatNGramLogitProcessor.to_str()


def _apply_decoding_guard(body: dict[str, Any], *, settings: QueryPathSettings, processor: Callable[[], str]) -> None:
    """Replace an allowlisted ``decoding_guard`` name with the server's own processor and limits."""

    name = body.pop("decoding_guard", None)
    if name is None:
        return
    if name not in DECODING_GUARDS:
        raise HTTPException(status_code=400, detail="unknown decoding guard")
    if not settings.sglang_enable_custom_logit_processor or settings.decoding_guard_ngram_size <= 0:
        raise HTTPException(status_code=400, detail="the decoding guard is not enabled on this server")
    body["custom_logit_processor"] = processor()
    body["custom_params"] = {
        "ngram_size": settings.decoding_guard_ngram_size, "window_size": settings.decoding_guard_window_size,
    }


async def _validate_chat_payload(body: dict[str, Any], *, max_new_tokens: int) -> bool:
    model = body.get("model", LOCAL_CHAT_MODEL)
    if model not in _COMPATIBLE_CHAT_MODELS:
        raise HTTPException(status_code=400, detail="unsupported model")
    body["model"] = LOCAL_CHAT_MODEL
    if "rid" in body:
        raise HTTPException(status_code=400, detail="request_id is required for cancellation correlation")
    if SERVER_ONLY_CHAT_FIELDS & set(body):
        raise HTTPException(status_code=400, detail="custom logit processors are set by the server only")
    request_id = body.pop("request_id", None)
    if request_id is not None:
        if not isinstance(request_id, str) or _REQUEST_ID.fullmatch(request_id) is None:
            raise HTTPException(status_code=400, detail="request_id is invalid")
        # The signed local backend supplies this durable, server-generated ID.
        # SGLang calls it ``rid``; clients never set that internal field.
        body["rid"] = request_id
    completion_tokens = body.pop("max_completion_tokens", None)
    if completion_tokens is not None and "max_tokens" in body and completion_tokens != body["max_tokens"]:
        raise HTTPException(status_code=400, detail="conflicting completion-token limits")
    max_tokens = completion_tokens if completion_tokens is not None else body.get("max_tokens", max_new_tokens)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= max_new_tokens:
        raise HTTPException(status_code=400, detail=f"max_tokens must be between 1 and {max_new_tokens}")
    body["max_tokens"] = max_tokens
    # The local process serves one durable Raven job per request.  Multiple
    # completions would multiply generation work while sharing one request ID,
    # telemetry record, cancellation target, and answer-token policy.
    completions = body.get("n", 1)
    if isinstance(completions, bool) or not isinstance(completions, int) or completions != 1:
        raise HTTPException(status_code=400, detail="n must be exactly 1")
    body["n"] = 1
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > MAX_CHAT_MESSAGES:
        raise HTTPException(status_code=400, detail="messages must contain 1..64 items")
    images = 0
    for message in messages:
        if not isinstance(message, dict) or not isinstance(message.get("role"), str):
            raise HTTPException(status_code=400, detail="invalid chat message")
        content = message.get("content")
        if isinstance(content, str):
            if not content:
                raise HTTPException(status_code=400, detail="chat content must be nonempty")
            continue
        if not isinstance(content, list) or not content:
            raise HTTPException(status_code=400, detail="chat content must be text or content parts")
        for part in content:
            if not isinstance(part, dict) or not isinstance(part.get("type"), str):
                raise HTTPException(status_code=400, detail="invalid chat content part")
            if part["type"] == "text":
                _text(part.get("text"), field="chat text")
            elif part["type"] == "image_url":
                images += 1
                await asyncio.to_thread(_validate_image_url, part)
            else:
                raise HTTPException(status_code=400, detail="unsupported chat content part")
    if images > MAX_CHAT_IMAGES:
        raise HTTPException(status_code=400, detail=f"at most {MAX_CHAT_IMAGES} verified images are supported")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise HTTPException(status_code=400, detail="stream must be a boolean")
    if "response_format" in body:
        body["response_format"] = _validate_structured_response_format(body["response_format"], image_count=images)
    body["stream"] = stream
    return body["stream"]


def _validate_structured_response_format(value: object, *, image_count: int) -> dict[str, object]:
    """Pass only the reviewed JSON-schema envelopes to SGLang (plus the v10 plan).

    The narrowed v1 envelope is a strict subset of base v1 and is also valid
    for text-only transport probes. Image/source authority stays with the
    signed caller; accepting this grammar does not grant visual authority.
    The v2 envelope is reserved for the trusted local backend's verified
    single-image branch. This runtime sees the image payload but deliberately
    does not receive source-selection identities, so it cannot independently
    establish the no-textual-source condition; that remains enforced before
    this hop by the signed caller and its parser.
    """

    if not isinstance(value, dict) or set(value) != {"type", "json_schema"} or value.get("type") != "json_schema":
        raise HTTPException(status_code=400, detail="structured response format is invalid")
    envelope = value.get("json_schema")
    if not isinstance(envelope, dict) or set(envelope) != {"name", "strict", "schema"}:
        raise HTTPException(status_code=400, detail="structured response format is invalid")
    name = envelope.get("name")
    expected = {
        # The v10 question plan (2026-11-02); a text call, never with an image.
        "raven_question_plan_v1": (_question_plan_schema(),),
        # The turn analysis before retrieval (2026-11-05); a text call, never with an image.
        # v1 stays accepted with v2 (plan 2026-11-08 A7): this server is
        # deployed before the dispatcher that sends v2.
        "raven_turn_analysis_v1": (_turn_analysis_v1_schema(),),
        "raven_turn_analysis_v2": (_turn_analysis_schema(),),
        "raven_library_answer_v1": (_structured_answer_schema(), _structured_answer_schema(image_only=True)),
        "raven_library_answer_v2": (_structured_answer_schema(allow_visual_observation=True),),
        "raven_library_image_educational_v3": tuple(_structured_answer_schema(educational_image_v3=True, image_only=only) for only in (False, True)),
    }
    if not isinstance(name, str) or name not in expected or envelope.get("strict") is not True or envelope.get("schema") not in expected[name]:
        raise HTTPException(status_code=400, detail="structured response format is invalid")
    if name in {"raven_library_answer_v2", "raven_library_image_educational_v3"} and not 1 <= image_count <= MAX_CHAT_IMAGES:
        raise HTTPException(status_code=400, detail="visual structured response format requires one verified image")
    if name == "raven_question_plan_v1" and image_count != 0:
        raise HTTPException(status_code=400, detail="question plan response format takes no image")
    if name in {"raven_turn_analysis_v1", "raven_turn_analysis_v2"} and image_count != 0:
        raise HTTPException(status_code=400, detail="turn analysis response format takes no image")
    return value


def _turn_analysis_schema() -> dict[str, object]:
    """Local copy of the v2 turn-analysis schema (``scr/shared/prompts/turn.py``, plan 2026-11-08 A7).

    This image does not import the application package; a test pins this copy
    to the Pydantic-generated schema, so the two cannot drift.
    """

    return {'additionalProperties': False,
     'description': 'The kind of one student message.',
     'properties': {'turn_type': {'enum': ['study_question', 'follow_up', 'social', 'unclear'],
                                  'title': 'Turn Type',
                                  'type': 'string'},
                    'refers_to_attachment': {'title': 'Refers To Attachment', 'type': 'boolean'},
                    'refers_to_selected_material': {'title': 'Refers To Selected Material', 'type': 'boolean'},
                    'search_query_en': {'maxLength': 300, 'title': 'Search Query En', 'type': 'string'},
                    'question_scope': {'enum': ['passage', 'whole_document', 'whole_course'],
                                       'title': 'Question Scope',
                                       'type': 'string'},
                    'sub_questions': {'items': {'maxLength': 300, 'type': 'string'},
                                      'maxItems': 4,
                                      'title': 'Sub Questions',
                                      'type': 'array'}},
     'required': ['turn_type', 'refers_to_attachment', 'refers_to_selected_material',
                  'search_query_en', 'question_scope', 'sub_questions'],
     'title': 'TurnAnalysis',
     'type': 'object'}


def _turn_analysis_v1_schema() -> dict[str, object]:
    """The v1 turn-analysis schema (2026-11-05), still accepted while dispatchers move to v2."""

    return {'additionalProperties': False,
     'description': 'The kind of one student message.',
     'properties': {'turn_type': {'enum': ['study_question', 'follow_up', 'social', 'unclear'],
                                  'title': 'Turn Type',
                                  'type': 'string'},
                    'refers_to_attachment': {'title': 'Refers To Attachment', 'type': 'boolean'},
                    'refers_to_selected_material': {'title': 'Refers To Selected Material', 'type': 'boolean'}},
     'required': ['turn_type', 'refers_to_attachment', 'refers_to_selected_material'],
     'title': 'TurnAnalysis',
     'type': 'object'}


def _question_plan_schema() -> dict[str, object]:
    """Local copy of the v10 plan schema (``scr/shared/prompts/plan.py``).

    This image does not import the application package; a test pins this copy
    to the Pydantic-generated schema, so the two cannot drift.
    """

    def text(max_length: int, min_length: int | None = None) -> dict[str, object]:
        value: dict[str, object] = {"maxLength": max_length, "type": "string"}
        if min_length is not None:
            value["minLength"] = min_length
        return value

    return {
        "additionalProperties": False,
        "properties": {
            "sub_questions": {
                "items": {
                    "additionalProperties": False,
                    "properties": {
                        "id": {"pattern": "^q[1-6]$", "type": "string"},
                        "text": text(400, 1),
                        "source_labels": {
                            "items": {"pattern": "^S[1-9][0-9]*$", "type": "string"},
                            "maxItems": 20, "type": "array",
                        },
                    },
                    "required": ["id", "text", "source_labels"],
                    "type": "object",
                },
                "maxItems": 6, "minItems": 1, "type": "array",
            },
            "diagnosis": {
                "additionalProperties": False,
                "properties": {
                    "likely_gap": text(400),
                    "needs_background": {"type": "boolean"},
                    "prerequisites": {"items": text(120, 1), "maxItems": 5, "type": "array"},
                },
                "required": ["likely_gap", "needs_background", "prerequisites"],
                "type": "object",
            },
            "strategy": {"enum": ["background_first", "direct_explain", "worked_example", "compare_contrast"], "type": "string"},
            "grounding": {"enum": ["sufficient", "partial", "insufficient"], "type": "string"},
        },
        "required": ["sub_questions", "diagnosis", "strategy", "grounding"],
        "type": "object",
    }


def _structured_answer_schema(*, allow_visual_observation: bool = False, image_only: bool = False, educational_image_v3: bool = False) -> dict[str, object]:
    """Local copy of the reviewed provider-facing schema, with no service data."""

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "text", "citations"],
        "properties": {
            "kind": {"type": "string", "enum": (["clarification", "image_interpretation"] if image_only else ["answer", "clarification", "image_interpretation"]) if educational_image_v3 else ["insufficient_sources"] if image_only else ["answer", "clarification", "insufficient_sources"] + (["visual_observation"] if allow_visual_observation else [])},
            "text": {"type": "string", "minLength": 1, "maxLength": 60_000},
            "citations": {
                "type": "array",
                "items": {"type": "string", "pattern": r"^S[1-9][0-9]*$"},
                "uniqueItems": True,
                "maxItems": 0 if image_only else 20,
            },
        },
    }


def _has_chat_image(body: dict[str, Any]) -> bool:
    return any(
        isinstance(message, dict) and isinstance(message.get("content"), list)
        and any(isinstance(part, dict) and part.get("type") == "image_url" for part in message["content"])
        for message in body.get("messages", [])
    )


def _validate_image_url(part: dict[str, Any]) -> None:
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, dict) else None
    if not isinstance(url, str):
        raise HTTPException(status_code=400, detail="image must be a data URI")
    matched = _IMAGE_DATA_URL.fullmatch(url)
    if matched is None:
        raise HTTPException(status_code=400, detail="image must be a supported data URI")
    try:
        decoded = base64.b64decode(matched.group(2), validate=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="image data is invalid") from None
    if not decoded or len(decoded) > MAX_CHAT_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="image exceeds the supported size")
    try:
        from PIL import Image
        with Image.open(BytesIO(decoded)) as image:
            width, height = image.size
            image.verify()
            if image.format not in {"PNG", "JPEG", "WEBP"} or getattr(image, "n_frames", 1) != 1:
                raise ValueError
    except (ImportError, OSError, ValueError):
        raise HTTPException(status_code=400, detail="image cannot be decoded as a supported static image") from None
    if width <= 0 or height <= 0 or width * height > MAX_CHAT_IMAGE_PIXELS:
        raise HTTPException(status_code=413, detail="image exceeds the supported pixel limit")
    if max(width, height) / min(width, height) > MAX_CHAT_IMAGE_ASPECT_RATIO:
        raise HTTPException(status_code=413, detail="image exceeds the supported aspect ratio")


def max_non_image_chat_bytes(settings: QueryPathSettings) -> int:
    """The serialized-byte limit of a text-only chat body for this window."""

    return settings.sglang_context_length * NON_IMAGE_CHAT_BYTES_PER_CONTEXT_TOKEN


def _serialized_size(value: dict[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


if __name__ == "__main__":  # pragma: no cover - exercised only by Modal's process wrapper.
    main()
