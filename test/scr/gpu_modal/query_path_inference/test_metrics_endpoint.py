"""The wrapper's ``/metrics`` endpoint, driven at ASGI level with a mocked SGLang.

OBSERVABILITY-MARKER: metrics-endpoint-tests-v1-20261005.
"""

from __future__ import annotations

import asyncio
import re
import runpy
import sys
from typing import Any

import httpx
import uvicorn

from scr.gpu_modal.query_path_inference import http_server
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.http_server import METRICS_PATH, create_app
from scr.gpu_modal.query_path_inference.providers import GpuExecutorOccupancy, QueryEmbedding, SparseEmbedding
from scr.gpu_modal.query_path_inference.runtime import QueryRuntimeObservability
from scr.gpu_modal.query_path_inference.serving_metrics import (
    SGLANG_RELAYED_FAMILIES,
    SGLANG_RELAYED_LABELS,
    WRAPPER_SERIES,
    GpuMemoryAttribution,
    KvObservation,
    SglangStartupReport,
)
from test.scr.gpu_modal.query_path_inference.test_serving_metrics import SGLANG_SAMPLE

_STUDENT_TEXT = "Ahmed-private-question-about-glaucoma"


class _Readiness:
    status = "ready"


class _Embedder:
    async def embed_queries(self, texts: tuple[str, ...]) -> tuple[QueryEmbedding, ...]:
        return tuple(QueryEmbedding(dense=(1.0, 0.0), sparse=SparseEmbedding(indices=(1,), values=(0.5,))) for _ in texts)


class _Runtime:
    embedder = _Embedder()
    reranker = object()

    def __init__(self, *, pool: int | None = 47_000) -> None:
        self.pool = pool

    def readiness(self) -> _Readiness:
        return _Readiness()

    def observability_snapshot(self) -> QueryRuntimeObservability:
        return QueryRuntimeObservability(
            ready=True,
            kv=KvObservation(values_per_token=73_728, element_bytes=2, kv_bytes_per_token=147_456,
                             basis="sglang_kv_pool_bytes", kv_pool_tokens=self.pool),
            sglang_startup=SglangStartupReport(kv_pool_tokens=self.pool, effective_max_running_requests=32),
            occupancy=GpuExecutorOccupancy(semaphore_limit=2, semaphore_in_use=1, reservation_capacity=66,
                                           reservations_held=4, waiting=3, max_queue_depth=64, refusals_total=5),
            embedding_module=None,
            reranker_module=None,
        )

    def gpu_memory_attribution(self) -> GpuMemoryAttribution:
        return GpuMemoryAttribution(
            device_used_bytes=20, device_total_bytes=24, processes_listed=True,
            by_owner={"sglang_process_tree": 16, "wrapper_process": 3, "unattributed": 1},
        )


def _sglang(text: str | None = SGLANG_SAMPLE, *, status: int = 200, seen: list[str] | None = None) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(f"{request.method} {request.url.path}")
        if text is None:
            raise httpx.ConnectError("SGLang is not listening")
        return httpx.Response(status, text=text)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000")


async def _get(app: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://query.test") as client:
        return await client.request(method, path, **kwargs)


def _samples(text: str) -> list[tuple[str, dict[str, str], str]]:
    parsed = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        matched = re.fullmatch(r"([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})? (\S+)", line)
        assert matched is not None, line
        labels = dict(re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="([^"]*)"', matched.group(2) or ""))
        parsed.append((matched.group(1), labels, matched.group(3)))
    return parsed


def test_metrics_relays_sglang_and_reports_wrapper_series() -> None:
    async def scenario() -> None:
        seen: list[str] = []
        app = create_app(runtime=_Runtime(), sglang_client=_sglang(seen=seen))
        response = await _get(app, "GET", METRICS_PATH)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
        assert seen == ["GET /metrics"]
        text = response.text
        for expected in (
            "rag_query_sglang_metrics_up 1",
            "rag_query_runtime_ready 1",
            "rag_query_http_admission_capacity 48",
            "rag_query_local_gpu_semaphore_limit 2",
            "rag_query_local_gpu_semaphore_in_use 1",
            "rag_query_local_gpu_queue_waiting 3",
            "rag_query_local_gpu_queue_waiting_limit 64",
            'rag_query_refusals_total{stage="local_gpu_queue"} 5',
            'rag_query_refusals_total{stage="http_admission"} 0',
            "rag_query_configured_max_running_requests 32",
            "rag_query_sglang_effective_max_running_requests 32",
            "rag_query_kv_values_per_token 73728",
            "rag_query_kv_element_bytes 2",
            "rag_query_kv_bytes_per_token 147456",
            'rag_query_kv_dtype_resolution{basis="sglang_kv_pool_bytes"} 1',
            "rag_query_kv_pool_tokens_at_startup 47000",
            "rag_query_kv_pool_requests_at_context_length 1",  # 47000 // 32768
            'rag_query_kv_guard_projection{assumed_peak="context_length"} 1',
            'rag_query_gpu_process_memory_bytes{owner="sglang_process_tree"} 16',
            'rag_query_gpu_process_memory_bytes{owner="wrapper_process"} 3',
            'rag_query_gpu_device_memory_bytes{kind="total"} 24',
            "rag_query_sglang_relay_rejected_samples 4",
            "sglang:num_queue_reqs{",
            "sglang:kv_used_tokens{",
        ):
            assert expected in text, expected

    asyncio.run(scenario())


def test_every_exposed_series_and_label_is_from_a_closed_vocabulary() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime(), sglang_client=_sglang())
        # Real traffic first, so any leak of request content would be visible.
        embedded = await _get(app, "POST", "/v1/embeddings", json={"model": "bge-m3", "input": [_STUDENT_TEXT]})
        assert embedded.status_code == 200
        text = (await _get(app, "GET", METRICS_PATH)).text
        assert _STUDENT_TEXT not in text and "Ahmed" not in text
        relayed_samples = {
            family + suffix for family in SGLANG_RELAYED_FAMILIES for suffix in ("", "_total", "_bucket", "_sum", "_count")
        }
        for name, labels, _value in _samples(text):
            if name.startswith("sglang:"):
                assert name in relayed_samples, name
                assert set(labels) <= SGLANG_RELAYED_LABELS, (name, labels)
                assert all(re.fullmatch(r"[A-Za-z0-9_.:+\-]{0,64}", value) for value in labels.values())
            else:
                declared = WRAPPER_SERIES.get(name)
                assert declared is not None, name
                vocabulary = declared[2]
                assert set(labels) == set(vocabulary), (name, labels)
                assert all(value in vocabulary[key] for key, value in labels.items()), (name, labels)

    asyncio.run(scenario())


def test_metrics_answers_while_every_admission_token_is_held_and_counts_refusals() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime(), sglang_client=_sglang(), settings=QueryPathSettings())
        held = [app.state.admission_tokens.get_nowait() for _ in range(app.state.settings.max_inputs)]
        refused = await _get(app, "GET", "/readyz")
        assert refused.status_code == 503
        response = await _get(app, "GET", METRICS_PATH)
        assert response.status_code == 200
        assert "rag_query_http_admission_in_use 48" in response.text
        assert 'rag_query_refusals_total{stage="http_admission"} 1' in response.text
        # The scrape itself neither took nor returned an admission token.
        assert app.state.admission_tokens.qsize() == 0
        for token in held:
            app.state.admission_tokens.put_nowait(token)

    asyncio.run(scenario())


def test_metrics_degrades_without_sglang_or_runtime() -> None:
    async def scenario() -> None:
        for client in (_sglang(None), _sglang("", status=500), _sglang("x" * (http_server.MAX_SGLANG_METRICS_BYTES + 1))):
            response = await _get(create_app(runtime=None, sglang_client=client), "GET", METRICS_PATH)
            assert response.status_code == 200
            assert "rag_query_sglang_metrics_up 0" in response.text
            assert "rag_query_runtime_ready 0" in response.text
            assert "sglang:" not in response.text

        class _Broken(_Runtime):
            def observability_snapshot(self):
                raise RuntimeError("snapshot bug")

            def gpu_memory_attribution(self):
                raise OSError("nvidia-smi missing")

        response = await _get(create_app(runtime=_Broken(pool=None), sglang_client=_sglang()), "GET", METRICS_PATH)
        assert response.status_code == 200
        assert "rag_query_runtime_ready 0" in response.text
        assert "rag_query_gpu_process_memory_bytes" not in response.text

    asyncio.run(scenario())


def test_unresolved_kv_width_omits_the_byte_figures_instead_of_guessing() -> None:
    class _Unresolved(_Runtime):
        def observability_snapshot(self) -> QueryRuntimeObservability:
            return QueryRuntimeObservability(
                ready=True, kv=KvObservation(values_per_token=73_728, basis="unresolved", kv_pool_tokens=None),
                sglang_startup=SglangStartupReport(), occupancy=None, embedding_module=None, reranker_module=None,
            )

    async def scenario() -> None:
        text = (await _get(create_app(runtime=_Unresolved(), sglang_client=_sglang("")), "GET", METRICS_PATH)).text
        assert 'rag_query_kv_dtype_resolution{basis="unresolved"} 1' in text
        assert "rag_query_kv_values_per_token 73728" in text
        for absent in ("rag_query_kv_bytes_per_token", "rag_query_kv_element_bytes", "rag_query_kv_guard_projection"):
            assert absent not in text

    asyncio.run(scenario())


def test_a_concurrent_scrape_is_refused_not_queued() -> None:
    async def scenario() -> None:
        app = create_app(runtime=_Runtime(), sglang_client=_sglang())
        async with app.state.metrics_scrape_lock:
            # Bounded, so a regression that queues behind the lock fails rather than hangs.
            response = await asyncio.wait_for(_get(app, "GET", METRICS_PATH), timeout=5)
        assert response.status_code == 503 and response.headers["retry-after"] == "1"
        assert (await _get(app, "GET", METRICS_PATH)).status_code == 200

    asyncio.run(scenario())


def test_module_entrypoint_serves_metrics(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(app=app, kwargs=kwargs))
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.query_path_inference.http_server", raising=False)
    runpy.run_module("scr.gpu_modal.query_path_inference.http_server", run_name="__main__")
    assert METRICS_PATH in {route.path for route in captured["app"].routes}
    assert captured["kwargs"] == {"host": "0.0.0.0", "port": 8080, "workers": 1}
