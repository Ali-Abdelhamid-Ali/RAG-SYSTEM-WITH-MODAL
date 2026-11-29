from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import runpy
import sys
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
import uvicorn

import scr.gpu_modal.query_path_inference.http_server as http_server
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.http_server import (
    DENSE_EMBEDDING_MODEL,
    HYBRID_EMBEDDING_MODEL,
    LOCAL_CHAT_MODEL,
    RERANKER_MODEL,
    NON_IMAGE_CHAT_BYTES_PER_CONTEXT_TOKEN,
    _bounded_response_iterator,
    _forward_stream,
    create_app,
    max_non_image_chat_bytes,
)
from scr.gpu_modal.query_path_inference.providers import (
    HYBRID_PARITY_PROBE_TEXTS,
    HybridParityReceipt,
    QueryAdmissionRejected,
    QueryEmbedding,
    RerankResult,
    SparseEmbedding,
)
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    HYBRID_DIMENSION,
    ModalBGEHybridEmbeddingProvider,
)
from scr.stores.library.answer_contract import structured_answer_json_schema
from scr.gpu_modal.query_path_inference import vision_wire_diagnostic
from scr.integrations.raven_job_service import _structured_answer_response_format
from scr.integrations.raven_chat_service import (
    MedMoHttpChatClient,
    ModelUnavailableError,
    RavenChatServiceSettings,
)


@dataclass(frozen=True)
class _Readiness:
    status: str = "ready"
    queue_depth: int = 0
    configured_max_inputs: int = 48
    configured_sglang_running_requests: int = 32
    kv_pool_tokens: int | None = None
    kv_bytes_per_token: int | None = None
    gpu_free_bytes_after_load: int | None = None
    resolved_kv_cache_dtype: str | None = None
    cold_start_seconds: float | None = None


class _Embedder:
    def __init__(
        self, *, reject: bool = False, parity_receipt: HybridParityReceipt | None = None, dimensions: int = 2,
    ) -> None:
        self.reject = reject
        self.dimensions = dimensions
        self.calls: list[tuple[str, ...]] = []
        self.parity_receipt = parity_receipt
        self.parity_calls = 0

    async def embed_queries(self, texts: tuple[str, ...]) -> tuple[QueryEmbedding, ...]:
        if self.reject:
            raise QueryAdmissionRejected()
        self.calls.append(texts)
        dense = (1.0, 0.0) if self.dimensions == 2 else (1.0,) * self.dimensions
        return tuple(
            QueryEmbedding(dense=dense, sparse=SparseEmbedding(indices=(3,), values=(0.5,)))
            for _ in texts
        )

    async def measure_existing_hybrid_parity(self, _texts: tuple[str, ...]) -> HybridParityReceipt:
        self.parity_calls += 1
        if self.parity_receipt is None:
            raise RuntimeError("test parity unavailable")
        return self.parity_receipt


class _Reranker:
    async def score_all(self, _query: str, documents: tuple[str, ...]) -> tuple[RerankResult, ...]:
        # Deliberately not sorted: endpoint preserves original document order.
        return tuple(RerankResult(index=index, score=score) for index, score in enumerate((0.1, 0.9, 0.4)[: len(documents)]))


class _Runtime:
    def __init__(
        self,
        *,
        ready: bool = True,
        reject: bool = False,
        parity_receipt: HybridParityReceipt | None = None,
        dimensions: int = 2,
    ) -> None:
        self.embedder = _Embedder(reject=reject, parity_receipt=parity_receipt, dimensions=dimensions)
        self.reranker = _Reranker()
        self._ready = ready

    def readiness(self) -> _Readiness:
        return _Readiness(status="ready" if self._ready else "unavailable")


class _ManagedRuntime(_Runtime):
    def __init__(self) -> None:
        super().__init__()
        self.started = False
        self.closed = False

    async def start(self) -> _Readiness:
        self.started = True
        return self.readiness()

    async def aclose(self) -> None:
        self.closed = True


def _sglang_client(seen: list[dict[str, Any]]) -> httpx.AsyncClient:
    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"model":"rag-query-medmo","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            yield b'data: {"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4},"choices":[]}\n\n'
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            return None

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "body": request.content, "headers": dict(request.headers)})
        return httpx.Response(200, stream=_Stream(), headers={"content-type": "text/event-stream"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000")


async def _request(app, method: str, path: str, **kwargs: object) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://query.test") as client:
        return await client.request(method, path, **kwargs)


def _parity_receipt(*, dense_cosine: float = 1.0, dense_max_abs_difference: float = 0.0) -> HybridParityReceipt:
    return HybridParityReceipt(
        flag_embedding_version="1.4.2",
        normalize_embeddings=True,
        probe_count=3,
        dense_cosine=dense_cosine,
        dense_max_abs_difference=dense_max_abs_difference,
        sparse_token_ids_exact=True,
        sparse_values_exact=True,
    )


def _settings_with_pinned_parity_receipt(tmp_path: Path, receipt: HybridParityReceipt) -> QueryPathSettings:
    base = QueryPathSettings()
    payload = receipt.payload(base)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    path = tmp_path / "hybrid-parity.json"
    path.write_bytes(encoded)
    return base.model_copy(
        update={
            "local_query_hybrid_parity_receipt_path": str(path),
            "local_query_hybrid_parity_receipt_sha256": hashlib.sha256(encoded).hexdigest(),
        }
    )


def test_health_and_safe_readiness_do_not_expose_runtime_paths_or_secrets() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime())
        assert (await _request(app, "GET", "/health")).json() == {"status": "ok"}
        response = await _request(app, "GET", "/readyz")
        assert response.status_code == 200
        assert response.json()["status"] == "ready"
        assert "path" not in response.text.lower()

    asyncio.run(scenario())


def test_lifespan_starts_and_closes_the_owned_runtime_once() -> None:
    async def scenario() -> None:
        runtime = _ManagedRuntime()
        app = create_app(runtime_factory=lambda: runtime)
        async with app.router.lifespan_context(app):
            assert app.state.runtime is runtime
            assert runtime.started is True
        assert runtime.closed is True
        assert app.state.runtime is None

    asyncio.run(scenario())


def test_module_entrypoint_constructs_the_complete_app_before_invoking_uvicorn(
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(app=app, kwargs=kwargs))
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.query_path_inference.http_server", raising=False)

    runpy.run_module("scr.gpu_modal.query_path_inference.http_server", run_name="__main__")

    app = captured["app"]
    paths = {route.path for route in app.routes}
    assert {"/health", "/readyz", "/v1/embeddings", "/v1/hybrid/embeddings", "/v1/rerank", "/v1/chat/completions"} <= paths
    # The gateway never forwarded a cancel, so the unreachable route was retired.
    assert "/v1/cancel" not in paths
    assert captured["kwargs"] == {"host": "0.0.0.0", "port": 8080, "workers": 1}
    assert captured["app"].state.hybrid_parity.status == "not_measured"


def test_embedding_endpoints_preserve_dense_and_hybrid_contracts_and_gate_hybrid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        receipt = _parity_receipt()
        runtime = _Runtime(parity_receipt=receipt)
        dense_app = create_app(runtime=runtime)
        dense = await _request(dense_app, "POST", "/v1/embeddings", json={"model": DENSE_EMBEDDING_MODEL, "input": ["عين"]})
        assert dense.status_code == 200
        assert dense.json() == {
            "object": "list", "model": DENSE_EMBEDDING_MODEL,
            "data": [{"object": "embedding", "index": 0, "embedding": [1.0, 0.0]}],
        }
        unavailable = await _request(
            dense_app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"}
        )
        assert unavailable.status_code == 503

        settings = _settings_with_pinned_parity_receipt(tmp_path, receipt)
        hybrid_app = create_app(runtime=runtime, settings=settings)
        measured = await _request(hybrid_app, "POST", "/internal/hybrid-parity")
        assert measured.status_code == 200
        hybrid = await _request(
            hybrid_app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"}
        )
        assert hybrid.status_code == 200
        assert hybrid.json()["model_revision"] == MODEL_REVISION
        assert hybrid.json()["data"][0]["sparse_embedding"] == {"indices": [3], "values": [0.5]}
        # /v1/embeddings, then the self-check's two route-path encodes of the
        # fixed probe (one per embedding route), then /v1/hybrid/embeddings.
        assert runtime.embedder.calls == [("عين",), HYBRID_PARITY_PROBE_TEXTS, HYBRID_PARITY_PROBE_TEXTS, ("عين",)]

        # Exercise the real legacy client against the exact response built by
        # the new query HTTP surface, rather than maintaining two mock schemas.
        client_runtime = _Runtime(parity_receipt=receipt, dimensions=HYBRID_DIMENSION)
        client_app = create_app(runtime=client_runtime, settings=settings)
        assert (await _request(client_app, "POST", "/internal/hybrid-parity")).status_code == 200
        emitted = await _request(
            client_app, "POST", "/v1/hybrid/embeddings",
            json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"},
        )
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=emitted.json(), request=request))
        provider = ModalBGEHybridEmbeddingProvider(http_client=httpx.Client(transport=transport))
        provider.gateway_url = "https://query.test"
        provider._gateway_request = lambda payload: (  # type: ignore[method-assign]
            json.dumps(payload, separators=(",", ":")).encode("utf-8"), {"content-type": "application/json"}
        )
        try:
            parsed = provider.embed_texts(["عين"])
        finally:
            provider._http.close()
        assert len(parsed) == 1
        assert len(parsed[0].dense) == HYBRID_DIMENSION
        assert parsed[0].sparse_indices == (3,)

    asyncio.run(scenario())


def test_hybrid_parity_measurement_is_one_shot_pinned_and_has_no_caller_input(tmp_path: Path) -> None:
    async def scenario() -> None:
        receipt = _parity_receipt()
        runtime = _Runtime(parity_receipt=receipt)
        settings = _settings_with_pinned_parity_receipt(tmp_path, receipt)
        app = create_app(runtime=runtime, settings=settings)

        before = await _request(app, "GET", "/internal/hybrid-parity")
        invalid_body = await _request(app, "POST", "/internal/hybrid-parity", content=b"{}")
        first = await _request(app, "POST", "/internal/hybrid-parity")
        second = await _request(app, "POST", "/internal/hybrid-parity")
        after = await _request(app, "GET", "/internal/hybrid-parity")

        assert before.status_code == 503
        assert before.json() == {"status": "unavailable"}
        assert invalid_body.status_code == 400
        assert first.status_code == second.status_code == after.status_code == 200
        assert first.json() == second.json() == after.json()
        assert len(first.json()["receipt_sha256"]) == 64
        assert "What is the retina" not in first.text
        assert runtime.embedder.parity_calls == 1

    asyncio.run(scenario())


def test_each_process_accepts_its_own_valid_timestamped_measurement(monkeypatch) -> None:
    async def scenario() -> None:
        timestamps = iter(("2026-10-03T10:00:00.000000+00:00", "2026-10-03T10:01:00.000000+00:00"))
        monkeypatch.setattr(http_server, "_measurement_timestamp", lambda: next(timestamps))
        receipt = _parity_receipt()
        first_app = create_app(runtime=_Runtime(parity_receipt=receipt))
        second_app = create_app(runtime=_Runtime(parity_receipt=receipt))

        first_measurement = await _request(first_app, "POST", "/internal/hybrid-parity")
        first_hybrid = await _request(
            first_app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"}
        )
        second_measurement = await _request(second_app, "POST", "/internal/hybrid-parity")
        second_hybrid = await _request(
            second_app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"}
        )

        assert first_measurement.status_code == first_hybrid.status_code == 200
        assert second_measurement.status_code == second_hybrid.status_code == 200
        assert first_measurement.json()["receipt"]["measured_at"] != second_measurement.json()["receipt"]["measured_at"]
        assert first_measurement.json()["receipt_sha256"] != second_measurement.json()["receipt_sha256"]

    asyncio.run(scenario())


def test_hybrid_parity_measurement_fails_closed_and_is_not_retried(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = _Runtime()
        app = create_app(runtime=runtime, settings=QueryPathSettings())

        first = await _request(app, "POST", "/internal/hybrid-parity")
        second = await _request(app, "POST", "/internal/hybrid-parity")
        hybrid = await _request(
            app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"}
        )

        assert first.status_code == second.status_code == 503
        assert first.json() == second.json() == {"status": "unavailable"}
        assert runtime.embedder.parity_calls == 1
        assert hybrid.status_code == 503

    asyncio.run(scenario())


def test_hybrid_parity_rejects_material_dense_differences_but_allows_dot_roundoff() -> None:
    async def scenario() -> None:
        anti_correlated = create_app(runtime=_Runtime(parity_receipt=_parity_receipt(dense_cosine=-1.0)))
        different_dense = create_app(runtime=_Runtime(parity_receipt=_parity_receipt(dense_max_abs_difference=1e-9)))
        roundoff_only = create_app(runtime=_Runtime(parity_receipt=_parity_receipt(dense_cosine=1.0 - 5e-13)))

        rejected_cosine = await _request(anti_correlated, "POST", "/internal/hybrid-parity")
        rejected_difference = await _request(different_dense, "POST", "/internal/hybrid-parity")
        accepted_roundoff = await _request(roundoff_only, "POST", "/internal/hybrid-parity")

        assert rejected_cosine.status_code == rejected_difference.status_code == 503
        assert accepted_roundoff.status_code == 200

    asyncio.run(scenario())


class _SelfCheckEmbedder(_Embedder):
    """Stub whose route-path encodes can be made to disagree or emit bad sparse output."""

    def __init__(self, *, parity_receipt: HybridParityReceipt | None, route_fault: str | None = None) -> None:
        super().__init__(parity_receipt=parity_receipt)
        self.route_fault = route_fault

    async def embed_queries(self, texts: tuple[str, ...]) -> tuple[QueryEmbedding, ...]:
        self.calls.append(texts)
        second_call = len(self.calls) == 2
        dense = (1.0, 0.0)
        sparse = SparseEmbedding(indices=(3, 7), values=(0.5, 0.25))
        if self.route_fault == "dense_differs" and second_call:
            dense = (0.0, 1.0)
        elif self.route_fault == "sparse_unsorted":
            sparse = SparseEmbedding(indices=(7, 3), values=(0.25, 0.5))
        elif self.route_fault == "sparse_empty":
            sparse = SparseEmbedding(indices=(), values=())
        elif self.route_fault == "sparse_negative":
            sparse = SparseEmbedding(indices=(3,), values=(-0.5,))
        return tuple(QueryEmbedding(dense=dense, sparse=sparse) for _ in texts)


class _SelfCheckRuntime(_ManagedRuntime):
    def __init__(self, *, parity_receipt: HybridParityReceipt | None, route_fault: str | None = None, ready: bool = True) -> None:
        super().__init__()
        self.embedder = _SelfCheckEmbedder(parity_receipt=parity_receipt, route_fault=route_fault)
        self._ready = ready


def test_the_owned_runtime_enables_hybrid_at_startup_without_any_manual_parity_call(capsys) -> None:
    """A cold serving container answers hybrid on its first request: the lifespan ran the self-check."""

    async def scenario() -> None:
        runtime = _SelfCheckRuntime(parity_receipt=_parity_receipt())
        app = create_app(runtime_factory=lambda: runtime)
        assert app.state.hybrid_parity.status == "not_measured"
        async with app.router.lifespan_context(app):
            # No POST /internal/hybrid-parity anywhere in this test.
            assert app.state.hybrid_parity.status == "available"
            status = await _request(app, "GET", "/internal/hybrid-parity")
            dense = await _request(app, "POST", "/v1/embeddings", json={"model": DENSE_EMBEDDING_MODEL, "input": "عين"})
            hybrid = await _request(app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"})
        assert status.status_code == dense.status_code == hybrid.status_code == 200
        assert hybrid.json()["data"][0]["embedding"] == dense.json()["data"][0]["embedding"]
        assert hybrid.json()["data"][0]["sparse_embedding"] == {"indices": [3, 7], "values": [0.5, 0.25]}
        assert hybrid.json()["model_revision"] == QueryPathSettings().index_embedding_revision
        assert runtime.embedder.parity_calls == 1
        # Exactly two route-path encodes of the fixed probe before any request.
        assert runtime.embedder.calls[:2] == [HYBRID_PARITY_PROBE_TEXTS, HYBRID_PARITY_PROBE_TEXTS]
        assert runtime.closed is True

    asyncio.run(scenario())
    printed = capsys.readouterr().out
    assert '"hybrid_self_check": "passed"' in printed
    assert not any(text in printed for text in HYBRID_PARITY_PROBE_TEXTS)


@pytest.mark.parametrize("receipt, route_fault, ready, reason", [
    (None, None, True, "parity_measurement_error"),
    (_parity_receipt(dense_max_abs_difference=1e-9), None, True, "parity_contract_mismatch"),
    (_parity_receipt(dense_cosine=-1.0), None, True, "parity_contract_mismatch"),
    (_parity_receipt(), "dense_differs", True, "hybrid_dense_differs_from_embeddings_route"),
    (_parity_receipt(), "sparse_unsorted", True, "sparse_output_invalid"),
    (_parity_receipt(), "sparse_empty", True, "sparse_output_invalid"),
    (_parity_receipt(), "sparse_negative", True, "sparse_output_invalid"),
    (_parity_receipt(), None, False, "runtime_unavailable"),
])
def test_a_failed_startup_self_check_keeps_hybrid_503_and_logs_only_a_reason_code(
    caplog, capsys, receipt, route_fault, ready, reason,
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        runtime = _SelfCheckRuntime(parity_receipt=receipt, route_fault=route_fault, ready=ready)
        app = create_app(runtime_factory=lambda: runtime)
        async with app.router.lifespan_context(app):
            assert app.state.hybrid_parity.status == "unavailable"
            assert app.state.hybrid_parity.failure_reason == reason
            hybrid = await _request(app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"})
            dense = await _request(app, "POST", "/v1/embeddings", json={"model": DENSE_EMBEDDING_MODEL, "input": "عين"})
            status = await _request(app, "GET", "/internal/hybrid-parity")
        assert runtime.embedder.parity_calls == (1 if ready else 0)
        return hybrid, dense, status

    with caplog.at_level("WARNING", logger=http_server.__name__):
        hybrid, dense, status = asyncio.run(scenario())

    assert hybrid.status_code == 503 and status.status_code == 503
    assert status.json() == {"status": "unavailable"}
    assert dense.status_code == (200 if ready else 503)  # the other routes are untouched by the outcome
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"reason={reason}" in logged and "/v1/hybrid/embeddings stays 503" in logged
    output = logged + capsys.readouterr().out
    assert "hybrid_self_check" not in output or '"passed"' not in output
    assert not any(text in output for text in (*HYBRID_PARITY_PROBE_TEXTS, "عين"))


def test_an_overrunning_startup_self_check_does_not_block_startup(monkeypatch, caplog) -> None:
    async def scenario() -> tuple[httpx.Response, str]:
        runtime = _SelfCheckRuntime(parity_receipt=_parity_receipt())
        release = asyncio.Event()

        async def slow_measure(_texts: tuple[str, ...]) -> HybridParityReceipt:
            runtime.embedder.parity_calls += 1
            await release.wait()
            return _parity_receipt()

        runtime.embedder.measure_existing_hybrid_parity = slow_measure  # type: ignore[method-assign]
        app = create_app(runtime_factory=lambda: runtime)
        async with app.router.lifespan_context(app):
            hybrid = await _request(app, "POST", "/v1/hybrid/embeddings", json={"model": HYBRID_EMBEDDING_MODEL, "input": "عين"})
            measuring = app.state.hybrid_parity.status
            release.set()
            await asyncio.shield(app.state.hybrid_parity.task)  # the shielded check finishes on its own
            assert app.state.hybrid_parity.status == "available"
        return hybrid, measuring

    monkeypatch.setattr(http_server, "HYBRID_STARTUP_SELF_CHECK_TIMEOUT_SECONDS", 0.05)
    with caplog.at_level("WARNING", logger=http_server.__name__):
        hybrid, measuring = asyncio.run(scenario())
    assert hybrid.status_code == 503 and measuring == "measuring"
    assert "reason=timeout" in "\n".join(record.getMessage() for record in caplog.records)


def test_an_injected_runtime_is_not_self_checked_by_the_lifespan() -> None:
    """Only the process that owns its runtime runs the GPU self-check; tests and callers that inject one do not."""

    async def scenario() -> None:
        runtime = _Runtime(parity_receipt=_parity_receipt())
        app = create_app(runtime=runtime)
        async with app.router.lifespan_context(app):
            assert app.state.hybrid_parity.status == "not_measured"
        assert runtime.embedder.parity_calls == 0 and runtime.embedder.calls == []

    asyncio.run(scenario())


def test_rerank_returns_all_finite_scores_in_original_input_order() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime())
        response = await _request(
            app, "POST", "/v1/rerank",
            json={"model": RERANKER_MODEL, "query": "q", "documents": ["one", "two", "three"]},
        )
        assert response.status_code == 200
        assert response.json()["data"] == [
            {"index": 0, "relevance_score": 0.1},
            {"index": 1, "relevance_score": 0.9},
            {"index": 2, "relevance_score": 0.4},
        ]

    asyncio.run(scenario())


def test_rerank_response_exposes_only_runtime_verified_revision() -> None:
    from scr.gpu_modal.query_path_inference.http_server import _rerank_response
    from scr.gpu_modal.query_path_inference.providers import RerankResult

    results = (RerankResult(index=0, score=0.1),)
    assert "model_revision" not in _rerank_response(results)
    assert _rerank_response(results, model_revision="a" * 40)["model_revision"] == "a" * 40
    assert "model_revision" not in _rerank_response(results, model_revision="not-a-revision")


def test_queue_rejection_is_visible_as_retryable_capacity_not_a_provider_trace() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime(reject=True))
        response = await _request(app, "POST", "/v1/embeddings", json={"input": "q"})
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert "queue" not in response.text.lower()

    asyncio.run(scenario())


def test_chat_proxies_stream_without_buffering_and_clamps_generation_to_the_answer_cap() -> None:
    async def scenario() -> None:
        seen: list[dict[str, Any]] = []
        upstream = _sglang_client(seen)
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            response = await _request(
                app, "POST", "/v1/chat/completions",
                json={
                    "model": "medmo-8b-fp8", "stream": True, "request_id": "chatcmpl-abc_1",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
        finally:
            await upstream.aclose()
        assert response.status_code == 200
        assert b"data: [DONE]" in response.content
        assert len(seen) == 1
        forwarded = __import__("json").loads(seen[0]["body"])
        assert forwarded["model"] == LOCAL_CHAT_MODEL
        assert forwarded["max_tokens"] == 8_000
        assert forwarded["stream"] is True
        assert forwarded["rid"] == "chatcmpl-abc_1"
        assert "request_id" not in forwarded

    asyncio.run(scenario())


def test_chat_forwards_only_the_reviewed_nonstreaming_structured_response_format() -> None:
    """The local allowlist preserves the exact schema envelope for SGLang."""
    async def scenario() -> None:
        seen: list[dict[str, Any]] = []
        upstream = _sglang_client(seen)
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "raven_library_answer_v1", "strict": True,
                # The legacy text envelope the deployed GPU still accepts until
                # its next redeploy (the backend stopped sending it 2026-11-02).
                "schema": http_server._structured_answer_schema(),
            },
        }
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            response = await _request(
                app, "POST", "/v1/chat/completions",
                json={
                    "model": "medmo-8b-fp8", "stream": True, "request_id": "chatcmpl-schema_1",
                    "messages": [{"role": "user", "content": "hello"}], "response_format": response_format,
                },
            )
        finally:
            await upstream.aclose()
        assert response.status_code == 200
        forwarded = __import__("json").loads(seen[0]["body"])
        assert forwarded["response_format"] == response_format
        assert forwarded["stream"] is True

    asyncio.run(scenario())


def test_real_raven_client_consumes_query_timeout_event_and_closes_cancelled_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server timeout event reaches the production Raven SSE parser intact."""

    def client_for(stream: httpx.AsyncByteStream) -> MedMoHttpChatClient:
        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

        client = MedMoHttpChatClient(
            RavenChatServiceSettings(
                site="raven.test", service_token="t" * 32,
                database_url="mysql+pymysql://unused", redis_url="redis://unused:6379/0",
                model_gateway_url="http://query.test", model_gateway_api_key="legacy-only-key",
                cursor_secret="c" * 32, max_new_tokens=512, request_timeout_seconds=1,
                connect_timeout_seconds=0.1, lock_lease_seconds=720,
            ),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        client._gateway_request = lambda **_kwargs: (  # type: ignore[method-assign]
            "http://query.test/v1/chat/completions", {"content-type": "application/json"}, b"{}"
        )
        return client

    def payload() -> dict[str, object]:
        return {
            "model": "medmo-8b-fp8", "stream": True, "max_tokens": 512,
            "messages": [{"role": "user", "content": "synthetic transport control"}],
        }

    class _BytesStream(httpx.AsyncByteStream):
        def __init__(self, chunks: tuple[bytes, ...], *, wait_after_first: bool = False) -> None:
            self._chunks = chunks
            self._wait_after_first = wait_after_first
            self.closed = False
            self.started = asyncio.Event()
            self._block = asyncio.Event()

        async def __aiter__(self):
            for index, chunk in enumerate(self._chunks):
                yield chunk
                if index == 0:
                    self.started.set()
                    if self._wait_after_first:
                        await self._block.wait()

        async def aclose(self) -> None:
            self.closed = True
            self._block.set()

    class _ForwardedUpstream(httpx.AsyncByteStream):
        def __init__(self, response: httpx.Response, timeout_seconds: float) -> None:
            self._response = response
            self._timeout_seconds = timeout_seconds

        async def __aiter__(self):
            async for chunk in _forward_stream(self._response, self._timeout_seconds):
                yield chunk

        async def aclose(self) -> None:
            await self._response.aclose()

    async def normal() -> None:
        stream = _BytesStream((
            b'data: {"model":"rag-query-medmo","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n',
            b'data: {"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4},"choices":[]}\n\n',
            b"data: [DONE]\n\n",
        ))
        client = client_for(stream)
        received: list[str] = []
        try:
            answer = await client._stream_completion(
                payload=payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                on_delta=lambda value: _append(received, value),
            )
        finally:
            await client.close()
        assert answer.text == "ok"
        assert answer.finish_reason == "stop"
        assert (answer.input_tokens, answer.output_tokens, answer.total_tokens) == (3, 1, 4)
        assert received == ["ok"]
        assert stream.closed is True

    async def timeout_after_headers() -> None:
        upstream_stream = _BytesStream((
            b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',
        ), wait_after_first=True)
        upstream = httpx.Response(200, stream=upstream_stream)
        client = client_for(_ForwardedUpstream(upstream, timeout_seconds=0.005))
        try:
            with pytest.raises(ModelUnavailableError, match="timed out"):
                await client._stream_completion(
                    payload=payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000,
                    on_delta=lambda _value: asyncio.sleep(0),
                )
        finally:
            await client.close()
        assert upstream_stream.closed is True

    async def cancellation() -> None:
        stream = _BytesStream((
            b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',
        ), wait_after_first=True)
        client = client_for(stream)
        first_delta = asyncio.Event()

        async def on_delta(_value: str) -> None:
            first_delta.set()

        task = asyncio.create_task(client._stream_completion(
            payload=payload(), timeout_seconds=1, invocation=None, maximum_bytes=60_000, on_delta=on_delta,
        ))
        await asyncio.wait_for(first_delta.wait(), timeout=0.5)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await client.close()
        assert stream.closed is True

    async def _append(values: list[str], value: str) -> None:
        values.append(value)

    asyncio.run(normal())
    asyncio.run(timeout_after_headers())
    asyncio.run(cancellation())

def test_chat_rejects_unbounded_completion_and_external_images_before_sglang() -> None:
    async def scenario() -> None:
        seen: list[dict[str, Any]] = []
        upstream = _sglang_client(seen)
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            too_many = await _request(
                app, "POST", "/v1/chat/completions",
                json={"max_tokens": 8_001, "messages": [{"role": "user", "content": "hello"}]},
            )
            external = await _request(
                app, "POST", "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.test/x.png"}}]}]},
            )
            internal_rid = await _request(
                app, "POST", "/v1/chat/completions",
                json={"rid": "browser-controlled", "messages": [{"role": "user", "content": "hello"}]},
            )
            multiple_completions = await _request(
                app, "POST", "/v1/chat/completions",
                json={"n": 2, "messages": [{"role": "user", "content": "hello"}]},
            )
            boolean_completions = await _request(
                app, "POST", "/v1/chat/completions",
                json={"n": True, "messages": [{"role": "user", "content": "hello"}]},
            )
            string_stream = await _request(
                app, "POST", "/v1/chat/completions",
                json={"stream": "false", "messages": [{"role": "user", "content": "hello"}]},
            )
        finally:
            await upstream.aclose()
        assert too_many.status_code == 400
        assert external.status_code == 400
        assert internal_rid.status_code == 400
        assert multiple_completions.status_code == 400
        assert boolean_completions.status_code == 400
        assert string_stream.status_code == 400
        assert seen == []

    asyncio.run(scenario())


def test_unready_runtime_never_proxies_models() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime(ready=False))
        assert (await _request(app, "GET", "/readyz")).status_code == 503
        assert (await _request(app, "POST", "/v1/embeddings", json={"input": "q"})).status_code == 503

    asyncio.run(scenario())


def test_admission_deadline_is_single_budget_across_slow_handler_and_response_setup() -> None:
    async def scenario() -> None:
        settings = QueryPathSettings(
            request_timeout_seconds=1,
            startup_timeout_seconds=1,
            retrieval_timeout_seconds=0.005,
            llm_timeout_seconds=0.005,
            end_to_end_timeout_seconds=0.01,
        )
        app = create_app(runtime=_Runtime(), settings=settings)

        @app.get("/slow-header")
        async def slow_header() -> dict[str, bool]:
            await asyncio.sleep(0.02)
            return {"late": True}

        response = await _request(app, "GET", "/slow-header")
        assert response.status_code == 504
        # A deadline failure must return the admission token rather than leave
        # the server permanently at reduced capacity.
        token = app.state.admission_tokens.get_nowait()
        app.state.admission_tokens.put_nowait(token)

    asyncio.run(scenario())


def test_cancelled_stream_releases_its_admission_token_only_after_iterator_cleanup() -> None:
    async def scenario() -> None:
        tokens: asyncio.Queue[object] = asyncio.Queue(maxsize=1)
        token = object()

        async def blocked_chunks():
            await asyncio.Event().wait()
            yield b"unreachable"

        iterator = _bounded_response_iterator(
            blocked_chunks(),
            deadline=asyncio.get_running_loop().time() + 1,
            token=token,
            tokens=tokens,
        )
        task = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        with suppress(RuntimeError):
            await iterator.aclose()
        assert tokens.get_nowait() is token

    asyncio.run(scenario())


def test_inner_stream_deadline_emits_one_timeout_event_and_closes_upstream() -> None:
    async def scenario() -> None:
        class _SlowUpstream(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                yield b"data: first\n\n"
                await asyncio.sleep(0.05)

            async def aclose(self) -> None:
                self.closed = True

        stream = _SlowUpstream()
        iterator = _forward_stream(httpx.Response(200, stream=stream), timeout_seconds=0.001)
        assert await anext(iterator) == b"data: first\n\n"
        assert await anext(iterator) == b'data: {"error":{"code":"stream_timeout"}}\n\n'
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        assert stream.closed is True

    asyncio.run(scenario())


def test_outer_stream_deadline_emits_one_timeout_event_and_does_not_duplicate_the_inner_event() -> None:
    async def scenario() -> None:
        tokens: asyncio.Queue[object] = asyncio.Queue(maxsize=1)
        token = object()

        async def outer_timeout_chunks():
            yield b"data: first\n\n"
            await asyncio.sleep(0.05)

        iterator = _bounded_response_iterator(
            outer_timeout_chunks(), deadline=asyncio.get_running_loop().time() + 0.001, token=token, tokens=tokens,
        )
        assert await anext(iterator) == b"data: first\n\n"
        assert await anext(iterator) == b'data: {"error":{"code":"stream_timeout"}}\n\n'
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        assert tokens.get_nowait() is token

        async def inner_timeout_chunks():
            yield b'data: {"error":{"code":"stream_timeout"}}\n\n'
            await asyncio.sleep(0.05)

        inner_iterator = _bounded_response_iterator(
            inner_timeout_chunks(), deadline=asyncio.get_running_loop().time() + 0.001, token=token, tokens=tokens,
        )
        assert await anext(inner_iterator) == b'data: {"error":{"code":"stream_timeout"}}\n\n'
        with pytest.raises(StopAsyncIteration):
            await anext(inner_iterator)
        assert tokens.get_nowait() is token

    asyncio.run(scenario())

def test_middleware_does_not_leak_an_admission_token_when_the_client_cancels_an_sse_response() -> None:
    async def scenario() -> None:
        settings = QueryPathSettings(
            max_inputs=2,
            target_inputs=1,
            sglang_max_running_requests=1,
        )
        app = create_app(runtime=_Runtime(), settings=settings)
        emitted = asyncio.Event()
        never_finish = asyncio.Event()

        @app.get("/blocking-sse")
        async def blocking_sse() -> StreamingResponse:
            async def chunks():
                emitted.set()
                yield b"data: first\n\n"
                await never_finish.wait()

            return StreamingResponse(chunks(), media_type="text/event-stream")

        task = asyncio.create_task(_request(app, "GET", "/blocking-sse"))
        await emitted.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        assert app.state.admission_tokens.qsize() == settings.max_inputs

    asyncio.run(scenario())


def test_chat_accepts_only_exact_visual_structured_schema_with_one_verified_image() -> None:
    """The co-resident allowlist forwards v2 only for its image branch."""
    import base64

    async def scenario() -> None:
        seen: list[dict[str, Any]] = []
        upstream = _sglang_client(seen)
        from io import BytesIO
        from PIL import Image
        image_bytes = BytesIO()
        Image.new("RGBA", (1, 1), (0, 0, 0, 255)).save(image_bytes, format="PNG")
        png = base64.b64encode(image_bytes.getvalue()).decode("ascii")
        visual = {
            "type": "json_schema",
            "json_schema": {
                "name": "raven_library_answer_v2", "strict": True,
                "schema": http_server._structured_answer_schema(allow_visual_observation=True),
            },
        }
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            valid = await _request(app, "POST", "/v1/chat/completions", json={
                "model": "medmo-8b-fp8", "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "Describe only what is visible."},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}},
                ]}], "response_format": visual,
            })
            no_image = await _request(app, "POST", "/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "hello"}], "response_format": visual,
            })
            unknown = await _request(app, "POST", "/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "hello"}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": "raven_library_answer_v3", "strict": True,
                    "schema": http_server._structured_answer_schema(allow_visual_observation=True),
                }},
            })
            malformed_name = await _request(app, "POST", "/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "hello"}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": ["raven_library_answer_v2"], "strict": True,
                    "schema": http_server._structured_answer_schema(allow_visual_observation=True),
                }},
            })
        finally:
            await upstream.aclose()
        assert valid.status_code == 200
        assert json.loads(seen[0]["body"])["response_format"] == visual
        assert no_image.status_code == 400
        assert unknown.status_code == 400
        assert malformed_name.status_code == 400

    asyncio.run(scenario())

@pytest.mark.parametrize('timeout,expected', [(0.01,408),(0.2,200)])
def test_configured_body_read_deadline_precedes_embedding(timeout, expected):
    async def exercise():
        runtime = _Runtime()
        app = create_app(settings=QueryPathSettings(body_read_timeout_seconds=timeout), runtime=runtime)
        async def body():
            yield b'{"model":"'
            await asyncio.sleep(0.04)
            yield (DENSE_EMBEDDING_MODEL+'","input":["public probe"]}').encode()
        result = await _request(app, 'POST', '/v1/embeddings', content=body(), headers={'content-type':'application/json'})
        assert result.status_code == expected
        assert len(runtime.embedder.calls) == (1 if expected == 200 else 0)
    asyncio.run(exercise())

@pytest.mark.parametrize('value', [float('nan'),float('inf'),-1,0,61])
def test_body_read_timeout_rejects_unbounded_values(value):
    with pytest.raises(ValueError):
        QueryPathSettings(body_read_timeout_seconds=value)

def test_body_read_timeout_default_and_environment_override():
    # 30 s (2026-11-03): a 5 s read refused a real chest X-ray upload with 408.
    assert QueryPathSettings().body_read_timeout_seconds == 30
    assert QueryPathSettings.from_env({'RAG_QUERY_BODY_READ_TIMEOUT_SECONDS':'10'}).body_read_timeout_seconds == 10


def _legacy_v1_image_only_envelope() -> dict[str, Any]:
    """The legacy v1 image-only envelope, which only the GPU copy still builds."""
    return {"type": "json_schema", "json_schema": {
        "name": "raven_library_answer_v1", "strict": True,
        "schema": http_server._structured_answer_schema(image_only=True),
    }}


@pytest.mark.parametrize("profile,image_count", [("mixed", 1), ("image_only", 1), ("plan", 0)])
def test_structured_transport_schema_matches_production_builder(profile, image_count):
    """Every caller-approved grammar crosses the actual Modal allowlist unchanged."""
    from scr.shared.prompts import plan

    value = plan.response_format() if profile == "plan" else _structured_answer_response_format(
        image_only=profile == "image_only",
    )
    assert http_server._validate_structured_response_format(value, image_count=image_count) is value


def test_the_question_plan_schema_crosses_only_without_an_image_and_unmutated():
    from scr.integrations.raven_chat_service import _validated_structured_answer_response_format
    from scr.shared.prompts import plan

    value = plan.response_format()
    assert _validated_structured_answer_response_format(value, image_count=0) == value
    for count in (1, 2):
        with pytest.raises(HTTPException):
            http_server._validate_structured_response_format(value, image_count=count)
        with pytest.raises(ValueError):
            _validated_structured_answer_response_format(value, image_count=count)
    mutated = plan.response_format()
    mutated["json_schema"]["schema"]["properties"]["strategy"]["enum"].append("lecture")
    with pytest.raises(HTTPException):
        http_server._validate_structured_response_format(mutated, image_count=0)
    with pytest.raises(ValueError):
        _validated_structured_answer_response_format(mutated, image_count=0)


@pytest.mark.parametrize("mutation", ["kind", "citations", "extra", "strict", "name", "required", "visual"])
def test_modal_singleton_schema_rejects_nearby_unreviewed_variants(mutation):

    value = _structured_answer_response_format(image_only=True)
    envelope = value["json_schema"]
    schema = envelope["schema"]
    if mutation == "kind":
        schema["properties"]["kind"]["enum"] = ["answer", "insufficient_sources"]
    elif mutation == "citations":
        schema["properties"]["citations"]["maxItems"] = 1
    elif mutation == "extra":
        schema["additionalProperties"] = True
    elif mutation == "strict":
        envelope["strict"] = False
    elif mutation == "name":
        envelope["name"] = "raven_library_answer_v3"
    elif mutation == "required":
        schema["required"] = ["kind", "text"]
    else:
        schema["properties"]["kind"]["enum"] = ["visual_observation"]
    with pytest.raises(HTTPException) as error:
        http_server._validate_structured_response_format(value, image_count=1)
    assert error.value.status_code == 400


def test_modal_http_forwards_image_only_probe_schema_byte_equivalent_without_image():
    """The paid R2 probe failed at this boundary before SGLang was called."""

    async def scenario():
        seen = []
        upstream = _sglang_client(seen)
        value = _legacy_v1_image_only_envelope()
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            response = await _request(app, "POST", "/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "Return insufficient_sources with no citations."}],
                "response_format": value,
            })
        finally:
            await upstream.aclose()
        assert response.status_code == 200
        assert len(seen) == 1
        assert json.loads(seen[0]["body"])["response_format"] == value

    asyncio.run(scenario())


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('educational_image_v3', [False, True])
def test_wire_diagnostic_preserves_exact_last_hop_bytes_and_raw_response(stream, caplog, educational_image_v3):
    import base64
    from io import BytesIO
    from PIL import Image
    import hashlib

    rid = '9b339c21-52f7-4e18-a9f9-d4adb54e471b'
    image = BytesIO()
    Image.new('RGB', (64, 64), (255, 0, 0)).save(image, format='PNG')
    uri = 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode()
    raw = '{"kind":"answer","text":"The circle is blue.","citations":[]}'
    response_bytes = (('data: ' + json.dumps({'choices':[{'delta':{'content':raw},'finish_reason':'stop'}]}) + '\n\ndata: [DONE]\n\n').encode()
                      if stream else raw.encode())
    class ResponseStream(httpx.AsyncByteStream):
        async def __aiter__(self): yield response_bytes
    async def scenario():
        all_bytes = []
        all_responses = []
        for configured in [None, '00000000-0000-0000-0000-000000000000', rid]:
            seen = []
            async def upstream(request):
                seen.append(request.content)
                return httpx.Response(200, stream=ResponseStream(), headers={'content-type':'text/event-stream' if stream else 'application/json'})
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url='http://sglang.invalid') as sg:
                app = create_app(runtime=_Runtime(), sglang_client=sg,
                    settings=QueryPathSettings(vision_wire_diagnostic_request_id=configured))
                body = {'request_id':rid, 'stream':stream, 'messages':[
                    {'role':'system','content':'GLOBAL_SECRET'}, {'role':'system','content':'POLICY_SECRET'},
                    {'role':'user','content':[{'type':'text','text':'QUESTION_SECRET'}, {'type':'image_url','image_url':{'url':uri}}]}],
                    'response_format':(_structured_answer_response_format(image_only=True) if educational_image_v3
                                       else _legacy_v1_image_only_envelope())}
                # Repeated matching requests can proceed; observation itself must occur once only.
                for _ in range(2):
                    response = await _request(app, 'POST', '/v1/chat/completions', json=body)
                    assert response.status_code == 200
                    all_responses.append(response.content)
                all_bytes.extend(seen)
        assert len(all_bytes) == 6 and len(set(all_bytes)) == 1
        assert all(content == response_bytes for content in all_responses)
        last = json.loads(all_bytes[0])
        assert last['rid'] == rid and last['messages'][0]['content'] == 'GLOBAL_SECRET\n\nPOLICY_SECRET'
        records = [json.loads(r.getMessage().removeprefix('vision_wire_diagnostic '))
                   for r in caplog.records if r.name == vision_wire_diagnostic.__name__]
        assert len(records) == 1
        assert records[0]['payload_sha256'] == hashlib.sha256(all_bytes[0]).hexdigest()
        assert records[0]['images'][0]['decoded_sha256'] == hashlib.sha256(image.getvalue()).hexdigest()
        for secret in ['GLOBAL_SECRET','POLICY_SECRET','QUESTION_SECRET',uri,raw]:
            assert secret not in caplog.text
    asyncio.run(scenario())


def test_wire_diagnostic_collection_failure_does_not_fail_model_request(monkeypatch, caplog):
    rid = '9b339c21-52f7-4e18-a9f9-d4adb54e471b'
    def broken(*args): raise RuntimeError('PRIVATE_DIAGNOSTIC_ERROR')
    monkeypatch.setattr(vision_wire_diagnostic, '_metadata', broken)
    async def scenario():
        seen = []
        async with _sglang_client(seen) as sg:
            app = create_app(runtime=_Runtime(), sglang_client=sg,
                settings=QueryPathSettings(vision_wire_diagnostic_request_id=rid))
            response = await _request(app, 'POST', '/v1/chat/completions', json={
                'request_id':rid, 'messages':[{'role':'user','content':'Describe the synthetic image.'}]})
            assert response.status_code == 200 and len(seen) == 1
            assert app.state.vision_wire_diagnostic.consumed is True
    asyncio.run(scenario())
    assert 'capture_failed' in caplog.text and 'PRIVATE_DIAGNOSTIC_ERROR' not in caplog.text

@pytest.mark.parametrize('image_only',[False,True])
def test_v3_educational_schema_crosses_exact_local_boundary_only_with_one_image(image_only):
    from scr.integrations.raven_chat_service import _validated_structured_answer_response_format
    value = _structured_answer_response_format(image_only=image_only)
    original = json.dumps(value,sort_keys=True)
    assert http_server._validate_structured_response_format(value,image_count=1) is value
    assert _validated_structured_answer_response_format(value,image_count=1) == value
    assert json.dumps(value,sort_keys=True) == original
    for count in (0,5):
        with pytest.raises(HTTPException):
            http_server._validate_structured_response_format(value,image_count=count)
        with pytest.raises(ValueError):
            _validated_structured_answer_response_format(value,image_count=count)


@pytest.mark.parametrize('mutation',['kinds','citations','extra','name','required'])
def test_v3_schema_nearby_mutations_are_not_accepted_by_either_transport(mutation):
    from scr.integrations.raven_chat_service import _validated_structured_answer_response_format
    value = _structured_answer_response_format(image_only=True)
    schema = value['json_schema']['schema']
    if mutation == 'kinds': schema['properties']['kind']['enum'].append('answer')
    elif mutation == 'citations': schema['properties']['citations']['maxItems'] = 1
    elif mutation == 'extra': schema['additionalProperties'] = True
    elif mutation == 'name': value['json_schema']['name'] = 'raven_library_answer_v1'
    else: schema['required'] = ['kind','text']
    with pytest.raises(HTTPException):
        http_server._validate_structured_response_format(value,image_count=1)
    with pytest.raises(ValueError):
        _validated_structured_answer_response_format(value,image_count=1)


def test_an_sglang_4xx_is_a_final_400_and_a_5xx_stays_a_503() -> None:
    """Owner, 2026-11-02: SGLang refusing a request (e.g. a prompt longer than
    its window) is final, so it must not look like an unavailable model."""

    async def scenario(status: int) -> httpx.Response:
        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"error": "input is longer than the context length"})

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000")
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            return await _request(
                app, "POST", "/v1/chat/completions", json={"messages": [{"role": "user", "content": "hello"}]},
            )
        finally:
            await upstream.aclose()

    refused = asyncio.run(scenario(400))
    assert refused.status_code == 400
    assert "context length" not in refused.text  # the upstream text is not echoed
    assert asyncio.run(scenario(500)).status_code == 503


def test_the_text_chat_body_limit_follows_the_serving_window() -> None:
    settings = QueryPathSettings()
    assert max_non_image_chat_bytes(settings) == settings.sglang_context_length * NON_IMAGE_CHAT_BYTES_PER_CONTEXT_TOKEN
    # The former fixed 98,304 bytes is exactly the 8,192-token window.
    assert max_non_image_chat_bytes(QueryPathSettings(sglang_context_length=8_192)) == 98_304
    assert max_non_image_chat_bytes(settings) == 393_216


def _guard_settings(**values) -> QueryPathSettings:
    return QueryPathSettings(**{"sglang_enable_custom_logit_processor": True, "decoding_guard_ngram_size": 12,
                                "decoding_guard_window_size": 1024, **values})


def _chat(app, body):
    return asyncio.run(_request(app, "POST", "/v1/chat/completions", json={
        "model": "medmo-8b-fp8", "messages": [{"role": "user", "content": "hello"}], **body,
    }))


@pytest.mark.parametrize("field", ["custom_logit_processor", "custom_params"])
def test_a_client_logit_processor_is_refused_before_sglang(field) -> None:
    seen: list[dict[str, Any]] = []
    upstream = _sglang_client(seen)
    app = create_app(runtime=_Runtime(), sglang_client=upstream, settings=_guard_settings())
    try:
        response = _chat(app, {field: "x"})
    finally:
        asyncio.run(upstream.aclose())
    assert response.status_code == 400 and seen == []


def test_the_named_guard_is_replaced_by_the_servers_own_processor_and_limits() -> None:
    seen: list[dict[str, Any]] = []
    upstream = _sglang_client(seen)
    app = create_app(runtime=_Runtime(), sglang_client=upstream, settings=_guard_settings(),
                     guard_processor=lambda: "SERVER-PROCESSOR")
    try:
        response = _chat(app, {"decoding_guard": "raven_no_repeat_ngram_v1"})
    finally:
        asyncio.run(upstream.aclose())
    assert response.status_code == 200
    forwarded = json.loads(seen[0]["body"])
    assert forwarded["custom_logit_processor"] == "SERVER-PROCESSOR"
    assert forwarded["custom_params"] == {"ngram_size": 12, "window_size": 1024}
    assert "decoding_guard" not in forwarded


@pytest.mark.parametrize(("settings", "name"), [
    (QueryPathSettings(), "raven_no_repeat_ngram_v1"),
    (_guard_settings(), "other_guard"),
])
def test_a_guard_the_server_does_not_run_is_refused(settings, name) -> None:
    seen: list[dict[str, Any]] = []
    upstream = _sglang_client(seen)
    app = create_app(runtime=_Runtime(), sglang_client=upstream, settings=settings,
                     guard_processor=lambda: "SERVER-PROCESSOR")
    try:
        response = _chat(app, {"decoding_guard": name})
    finally:
        asyncio.run(upstream.aclose())
    assert response.status_code == 400 and seen == []


def test_turn_analysis_v1_and_v2_are_both_accepted_without_an_image() -> None:
    """Plan 2026-11-08 A7: the server takes v2 and still v1, and is deployed first."""

    from fastapi import HTTPException

    from scr.shared.prompts import turn

    v1 = {"type": "json_schema", "json_schema": {
        "name": "raven_turn_analysis_v1", "strict": True, "schema": http_server._turn_analysis_v1_schema(),
    }}
    v2 = turn.response_format()
    assert v2["json_schema"]["name"] == "raven_turn_analysis_v2"
    for value in (v1, v2):
        assert http_server._validate_structured_response_format(value, image_count=0) is value
        with pytest.raises(HTTPException):
            http_server._validate_structured_response_format(value, image_count=1)
    # The names are not interchangeable: each carries its own schema.
    swapped = {"type": "json_schema", "json_schema": {**v2["json_schema"], "name": "raven_turn_analysis_v1"}}
    with pytest.raises(HTTPException):
        http_server._validate_structured_response_format(swapped, image_count=0)
    assert set(http_server._turn_analysis_v1_schema()["required"]) == {
        "turn_type", "refers_to_attachment", "refers_to_selected_material",
    }


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Already borrowed", "already_borrowed"),
        ("CUDA out of memory. Tried to allocate 2.00 GiB", "cuda_oom"),
        ("CUDA error: an illegal memory access was encountered", "cuda_error"),
        ("something else entirely", "other"),
    ],
)
def test_a_provider_failure_logs_a_fixed_reason_and_never_its_message(caplog, message: str, reason: str) -> None:
    async def failing(*_: object) -> None:
        raise RuntimeError(message)

    with caplog.at_level("WARNING", logger=http_server.__name__):
        with pytest.raises(HTTPException) as raised:
            asyncio.run(http_server._call_provider(failing, "student text"))
    assert raised.value.status_code == 503
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert f"reason={reason}" in logged and "error_class=RuntimeError" in logged
    assert message not in logged and "student text" not in logged


def test_grouped_rerank_scores_each_group_like_a_single_request() -> None:
    """Plan 2026-11-11: one request carries a question's groups; each keeps its own scores."""

    async def scenario() -> None:
        app = create_app(runtime=_Runtime())
        single = await _request(app, "POST", "/v1/rerank",
                                json={"model": RERANKER_MODEL, "query": "q", "documents": ["one", "two"]})
        grouped = await _request(app, "POST", "/v1/rerank", json={"model": RERANKER_MODEL, "groups": [
            {"query": "q", "documents": ["one", "two"]}, {"query": "q2", "documents": ["a", "b", "c"]}]})
        assert grouped.status_code == 200
        body = grouped.json()
        assert body["groups"][0]["data"] == single.json()["data"]
        assert [item["index"] for item in body["groups"][1]["data"]] == [0, 1, 2]

    asyncio.run(scenario())


def test_grouped_rerank_refuses_bad_shapes_and_fails_whole_on_a_group_error() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime())
        too_many = [{"query": "q", "documents": ["d"]}] * 9
        for payload in ({"groups": []}, {"groups": too_many}, {"groups": [{"query": "", "documents": ["d"]}]},
                        {"query": "q", "groups": [{"query": "q", "documents": ["d"]}]}):
            response = await _request(app, "POST", "/v1/rerank", json={"model": RERANKER_MODEL, **payload})
            assert response.status_code == 400

        async def failing(query, documents):
            if query == "bad":
                raise ValueError("rerank query-document pair exceeds rerank_max_length")
            return tuple(RerankResult(index=i, score=0.5) for i in range(len(documents)))

        runtime = _Runtime()
        runtime.reranker.score_all = failing  # type: ignore[method-assign]
        app = create_app(runtime=runtime)
        response = await _request(app, "POST", "/v1/rerank", json={"model": RERANKER_MODEL, "groups": [
            {"query": "ok", "documents": ["d"]}, {"query": "bad", "documents": ["d"]}]})
        assert response.status_code == 400   # the client then sends the groups one by one

    asyncio.run(scenario())


def test_the_sglang_pool_admits_every_container_input() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime())
        async with app.router.lifespan_context(app):
            client = app.state.sglang_client
            pool = client._transport._pool
            assert pool._max_connections == app.state.settings.max_inputs
            assert pool._max_keepalive_connections == app.state.settings.max_inputs

    asyncio.run(scenario())


def test_a_chat_that_never_reaches_sglang_is_marked_not_reached() -> None:
    """2026-11-29: a stale keep-alive connection to SGLang failed chats in 8-18 ms, unmarked."""

    from scr.gpu_modal.query_path_inference.http_server import SGLANG_NOT_REACHED

    async def scenario(error: Exception) -> httpx.Response:
        async def handler(request: httpx.Request) -> httpx.Response:
            raise error

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000")
        try:
            app = create_app(runtime=_Runtime(), sglang_client=upstream)
            return await _request(
                app, "POST", "/v1/chat/completions",
                json={"model": "medmo-8b-fp8", "messages": [{"role": "user", "content": "hello"}]},
            )
        finally:
            await upstream.aclose()

    for error in (httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("full")):
        response = asyncio.run(scenario(error))
        assert response.status_code == 503 and response.headers["X-RAG-Refusal"] == SGLANG_NOT_REACHED
    # A read error may follow work SGLang already did: it stays unmarked.
    response = asyncio.run(scenario(httpx.ReadError("reset")))
    assert response.status_code == 503 and "X-RAG-Refusal" not in response.headers


def test_the_sglang_client_keeps_idle_connections_below_sglangs_window() -> None:
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    assert QueryPathSettings.from_env({}).sglang_client_keepalive_seconds == 2.0
    with pytest.raises(Exception):
        QueryPathSettings.from_env({"RAG_QUERY_SGLANG_CLIENT_KEEPALIVE_SECONDS": "0"})
