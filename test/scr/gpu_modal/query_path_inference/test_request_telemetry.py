"""One safe ``gpu_request`` line per GPU-server request and per model-lane call.

Plan 2026-11-10 (phase 1): the line carries the caller's ``X-Request-ID`` and
trace id, a route label, the status, the duration, the queue wait and a fixed
refusal reason -- never request text, a model output or an error message.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

import scr.gpu_modal.query_path_inference.http_server as http_server
import scr.gpu_modal.query_path_inference.providers as providers
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.http_server import create_app
from scr.gpu_modal.query_path_inference.providers import (
    GpuRequestTelemetry,
    ModelLane,
    QueryAdmissionRejected,
    QueryEmbedding,
    QueryGpuExecutor,
    SparseEmbedding,
    gpu_request_scope,
)
from scr.gpu_modal.shared import json_log

_REQUEST_ID = "4b1f6c0e-2d1a-4f7e-9a51-0c4d2b7e8f10"
_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
_TRACEPARENT = f"00-{_TRACE_ID}-b7ad6b7169203331-01"
_STUDENT_TEXT = "PRIVATE STUDENT QUESTION about the retina"


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    lines: list[tuple[str, dict[str, Any]]] = []

    def sink(event: str, **fields: Any) -> bool:
        lines.append((event, fields))
        return True

    monkeypatch.setattr(json_log, "emit", sink)
    return lines


class _Readiness:
    status = "ready"


class _Embedder:
    def __init__(self, *, reject: bool = False) -> None:
        self.reject = reject

    async def embed_queries(self, texts: tuple[str, ...]) -> tuple[QueryEmbedding, ...]:
        if self.reject:
            raise QueryAdmissionRejected()
        return tuple(QueryEmbedding(dense=(1.0, 0.0), sparse=SparseEmbedding(indices=(3,), values=(0.5,))) for _ in texts)


class _Runtime:
    def __init__(self, *, reject: bool = False) -> None:
        self.embedder = _Embedder(reject=reject)
        self.reranker = None

    def readiness(self) -> _Readiness:
        return _Readiness()


def _sglang_client() -> httpx.AsyncClient:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "model output text"}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:8000")


async def _request(app, method: str, path: str, **kwargs: object) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://query.test") as client:
        return await client.request(method, path, **kwargs)


def _gpu_lines(emitted: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    assert {event for event, _ in emitted} <= {"gpu_request"}
    return [fields for _, fields in emitted]


def test_a_chat_request_logs_one_line_with_the_callers_request_and_trace_ids(emitted) -> None:
    upstream = _sglang_client()
    app = create_app(runtime=_Runtime(), sglang_client=upstream)
    try:
        response = asyncio.run(_request(
            app, "POST", "/v1/chat/completions",
            headers={"X-Request-ID": _REQUEST_ID, "traceparent": _TRACEPARENT},
            json={"model": "medmo-8b-fp8", "request_id": "job-1", "messages": [{"role": "user", "content": _STUDENT_TEXT}]},
        ))
    finally:
        asyncio.run(upstream.aclose())

    assert response.status_code == 200
    [line] = [fields for fields in _gpu_lines(emitted) if fields.get("route_label") == "chat"]
    assert line["request_id"] == _REQUEST_ID and line["trace_id"] == _TRACE_ID
    assert line["http_status"] == 200 and line["outcome"] == "success"
    assert isinstance(line["duration_ms"], int) and "refusal_reason" not in line
    assert _STUDENT_TEXT not in repr(emitted) and "model output text" not in repr(emitted)
    # Every field survives the GPU renderer's allowlist unredacted.
    payload = json.loads(json_log.render("gpu_request", line)[0])
    assert payload["event"] == "gpu_request" and payload["service"] == "gpu-query"
    assert {key: payload[key] for key in line} == line


def test_an_admission_refusal_logs_its_fixed_reason(emitted) -> None:
    app = create_app(runtime=_Runtime(), settings=QueryPathSettings())
    while not app.state.admission_tokens.empty():
        app.state.admission_tokens.get_nowait()

    response = asyncio.run(_request(app, "GET", "/health", headers={"X-Request-ID": _REQUEST_ID}))

    assert response.status_code == 503
    [line] = _gpu_lines(emitted)
    assert line == {
        "route_label": "health", "http_status": 503, "duration_ms": line["duration_ms"],
        "outcome": "failure", "request_id": _REQUEST_ID, "refusal_reason": "admission_full",
    }


def test_a_full_gpu_queue_is_named_executor_full(emitted) -> None:
    app = create_app(runtime=_Runtime(reject=True))
    response = asyncio.run(_request(
        app, "POST", "/v1/embeddings", headers={"X-Request-ID": _REQUEST_ID},
        json={"model": "bge-m3", "input": [_STUDENT_TEXT]},
    ))

    assert response.status_code == 503
    [line] = _gpu_lines(emitted)
    assert line["route_label"] == "embeddings" and line["refusal_reason"] == "executor_full"
    assert line["request_id"] == _REQUEST_ID and _STUDENT_TEXT not in repr(emitted)


def test_a_malformed_request_id_or_traceparent_is_dropped_not_echoed(emitted) -> None:
    app = create_app(runtime=_Runtime())
    asyncio.run(_request(app, "GET", "/health", headers={"X-Request-ID": "bad id <script>", "traceparent": "garbage"}))

    [line] = _gpu_lines(emitted)
    assert "request_id" not in line and "trace_id" not in line
    assert "script" not in repr(emitted)


def test_an_unknown_path_never_becomes_a_route_label(emitted) -> None:
    app = create_app(runtime=_Runtime())
    asyncio.run(_request(app, "GET", "/v1/" + "student-secret-path"))

    [line] = _gpu_lines(emitted)
    assert line["route_label"] == "unmatched" and line["http_status"] == 404
    assert "secret" not in repr(emitted)


def test_a_model_lane_logs_one_line_per_batch_and_hands_its_wait_to_each_request(emitted) -> None:
    async def scenario() -> list[GpuRequestTelemetry]:
        executor = QueryGpuExecutor(QueryPathSettings())
        release = asyncio.Event()

        def process(items: list[tuple[str, ...]]) -> list[int]:
            return [len(item) for item in items]

        lane: ModelLane[tuple[str, ...], int] = ModelLane(
            name="embedding", executor=executor, process=process, units=len, max_units=64, window_seconds=0.01,
        )

        async def one(texts: tuple[str, ...]) -> GpuRequestTelemetry:
            telemetry = GpuRequestTelemetry()
            with gpu_request_scope(telemetry, request_id=None, trace_id=None):
                await release.wait()
                await lane.submit(texts)
            return telemetry

        tasks = [asyncio.create_task(one(("a", "b"))), asyncio.create_task(one(("c",)))]
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        await lane.aclose()
        await executor.aclose()
        return results

    first, second = asyncio.run(scenario())

    [line] = _gpu_lines(emitted)
    assert line["route_label"] == "embedding_lane" and line["outcome"] == "success"
    assert line["batch_size"] == 2 and line["count"] == 3
    assert isinstance(line["queue_wait_ms"], int) and isinstance(line["duration_ms"], int)
    assert first.batch_size == second.batch_size == 2
    assert first.queue_wait_ms is not None and second.queue_wait_ms is not None


def test_the_renderer_writes_only_allowlisted_json(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(json_log._METRICS_LOGGER, "handlers", [])
    providers.emit_gpu_metric(
        route_label="chat", http_status=503, duration_ms=12, request_id=_REQUEST_ID, trace_id=_TRACE_ID,
        refusal_reason="Already Borrowed: " + _STUDENT_TEXT, outcome="failure", prompt=_STUDENT_TEXT,
        batch_size=True, queue_wait_ms=-1,
    )

    [rendered] = capsys.readouterr().err.splitlines()
    payload = json.loads(rendered)
    assert payload["event"] == "gpu_request" and payload["service"] == "gpu-query"
    assert payload["request_id"] == _REQUEST_ID and payload["trace_id"] == _TRACE_ID
    assert payload["refusal_reason"] == "[redacted]" and "prompt" not in payload
    assert "batch_size" not in payload and "queue_wait_ms" not in payload
    assert payload["level"] == "error"
    assert _STUDENT_TEXT not in rendered


def test_a_plain_logger_line_becomes_json_with_its_site_and_ids_but_never_its_message(capsys) -> None:
    import logging

    json_log.configure_gpu_json_logging(environment="production", logger_names=("rag.gpu_test_plain",))
    with json_log.correlation_scope(request_id=_REQUEST_ID, trace_id=_TRACE_ID):
        logging.getLogger("rag.gpu_test_plain").warning("student said %s", _STUDENT_TEXT)

    rendered = capsys.readouterr().err
    payload = json.loads(rendered.strip().splitlines()[-1])
    assert payload["event"] == "application_log" and payload["environment"] == "production"
    assert payload["request_id"] == _REQUEST_ID and payload["trace_id"] == _TRACE_ID
    assert _STUDENT_TEXT not in rendered and "student said" not in rendered


def test_main_configures_the_gpu_process_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    configured: dict[str, Any] = {}
    monkeypatch.setattr(http_server, "configure_gpu_json_logging", lambda **kwargs: configured.update(kwargs))
    monkeypatch.setattr(http_server.uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.delenv(http_server.OBSERVABILITY_ENVIRONMENT_VARIABLE, raising=False)

    http_server.main()

    assert configured == {"environment": "production", "logger_names": (http_server._LOG.name,)}
