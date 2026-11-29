"""Real collectors, bounded labels, OpenMetrics exemplars and Redis transparency."""
from __future__ import annotations

import asyncio

from prometheus_client import generate_latest
from prometheus_client.openmetrics.exposition import generate_latest as openmetrics
import pytest

from scr import operational_metrics as metrics
from scr.observability import SafeStageTimer, correlation_context, log_metric
from scr.telemetry.redis import ObservedRedis


@pytest.fixture
def collected(monkeypatch):
    active = metrics.StageMetrics()
    monkeypatch.setattr(metrics, "_metrics", active)
    return active


def test_dependency_counters_durations_and_exemplars_share_existing_safe_events(collected):
    with correlation_context(trace_id="a" * 32, request_id="req-1", job_id="job-1"):
        with SafeStageTimer.begin("sql_query", sql_name="select_rag_chat_jobs", question="PRIVATE QUESTION"):
            pass
        with SafeStageTimer.begin("qdrant_request", provider="qdrant", qdrant_operation="query_points"):
            pass
        log_metric("frappe_call", http_method="POST", http_status=503, duration_ms=12, question="PRIVATE QUESTION")
    registry = collected.registry
    assert registry.get_sample_value("rag_db_query_duration_seconds_count", {"query": "select_rag_chat_jobs"}) == 1
    assert registry.get_sample_value("rag_qdrant_request_duration_seconds_count", {"operation": "query_points", "outcome": "success"}) == 1
    assert registry.get_sample_value("rag_frappe_requests_total", {"method": "POST", "status_class": "5xx"}) == 1
    text = openmetrics(registry).decode()
    assert 'trace_id="' + "a" * 32 + '"' in text
    for secret in ("PRIVATE QUESTION", "req-1", "job-1"):
        assert secret not in text
    assert "trace_id" not in generate_latest(registry).decode(), "trace id must be an exemplar only"


def test_unbounded_sql_and_state_values_collapse_to_unknown_labels(collected):
    log_metric("stage_end", stage="sql_query", duration_ms=1, outcome="success", sql_name="student_secret")
    metrics.observe_job_transition(kind="student_secret", previous="student_secret", current="pending", failure_kind="student_secret")
    metrics.observe_job_transition(kind="answer", previous="pending", current="pending", failure_kind="none")
    text = generate_latest(collected.registry).decode()
    assert "student_secret" not in text
    assert collected.registry.get_sample_value("rag_db_query_duration_seconds_count", {"query": "other"}) == 1
    assert collected.registry.get_sample_value("rag_job_transitions_total", {"kind": "unknown", "from": "unknown", "to": "pending", "failure_kind": "unknown"}) == 1


@pytest.mark.anyio
async def test_redis_timing_preserves_result_errors_and_never_serializes_commands(collected):
    class Client:
        async def get(self, key):
            assert key == "PRIVATE KEY"
            return "PRIVATE ANSWER"
        async def set(self, key, value):
            raise RuntimeError("PRIVATE ANSWER")
        async def ping(self):
            raise asyncio.CancelledError()
    redis = ObservedRedis(Client(), timer_factory=SafeStageTimer.begin, enabled=lambda: True)
    with correlation_context(trace_id="a" * 32):
        assert await redis.get("PRIVATE KEY") == "PRIVATE ANSWER"
        with pytest.raises(RuntimeError):
            await redis.set("PRIVATE KEY", "PRIVATE QUESTION")
        with pytest.raises(asyncio.CancelledError):
            await redis.ping()
    text = openmetrics(collected.registry).decode()
    assert "PRIVATE" not in text
    for operation, outcome in (("get", "success"), ("set", "failure"), ("ping", "cancelled")):
        assert collected.registry.get_sample_value("rag_redis_request_duration_seconds_count", {"operation": operation, "outcome": outcome}) == 1


@pytest.mark.anyio
async def test_redis_disabled_adds_no_logs_or_spans():
    class Client:
        async def get(self, key):
            return key
    def unexpected(*args, **kwargs):
        raise AssertionError("off must never start a timer")
    redis = ObservedRedis(Client(), timer_factory=unexpected, enabled=lambda: False)
    assert await redis.get("value") == "value"


@pytest.mark.parametrize("accept,content_type", [
    ("application/openmetrics-text", "application/openmetrics-text"),
    ("text/plain", "text/plain"),
])
def test_private_handler_negotiates_exemplars_without_binding_a_socket(collected, accept, content_type):
    from io import BytesIO
    collected.observe({"event": "stage_end", "stage": "generation", "outcome": "success", "duration_ms": 5, "trace_id": "a" * 32})
    handler = object.__new__(metrics.make_handler(collected, "x" * 32))
    handler.headers = {"Authorization": "Bearer " + "x" * 32, "Accept": accept}
    handler.path = "/metrics"
    handler.wfile = BytesIO()
    response = {}
    handler.send_response = lambda status: response.update(status=status)
    handler.send_header = lambda key, value: response.update({key: value})
    handler.end_headers = lambda: None
    handler.do_GET()
    assert response["status"] == 200
    assert response["Content-Type"].startswith(content_type)
    assert (b'trace_id="' in handler.wfile.getvalue()) == (accept == "application/openmetrics-text")
    assert b"Bearer" not in handler.wfile.getvalue()
    handler.headers["Authorization"] = "Bearer incorrect"
    handler.do_GET()
    assert response["status"] == 401


def test_sync_client_and_redis_pipeline_preserve_results_without_parameters(collected):
    from scr.telemetry.client import ObservedSyncClient
    from scr.telemetry.redis import ObservedSyncRedis
    from scr.telemetry.vocabulary import QDRANT_OPERATIONS
    class Client:
        def query_points(self, **kwargs):
            assert kwargs["query"] == "PRIVATE QUERY"
            return ["PRIVATE RESULT"]
        def pipeline(self):
            return self
        def incr(self, key):
            return self
        def expire(self, key, seconds):
            return self
        def execute(self):
            return [1, True]
    client = Client()
    qdrant = ObservedSyncClient(client, timer_factory=SafeStageTimer.begin, enabled=lambda: True,
                                stage="qdrant_request", provider="qdrant", operations=QDRANT_OPERATIONS,
                                operation_field="qdrant_operation")
    assert qdrant.query_points(query="PRIVATE QUERY") == ["PRIVATE RESULT"]
    redis = ObservedSyncRedis(client, timer_factory=SafeStageTimer.begin, enabled=lambda: True)
    pipeline = redis.pipeline()
    pipeline.incr("PRIVATE KEY")
    pipeline.expire("PRIVATE KEY", 60)
    assert pipeline.execute() == [1, True]
    assert collected.registry.get_sample_value("rag_redis_request_duration_seconds_count", {"operation": "execute", "outcome": "success"}) == 1
    assert "PRIVATE" not in generate_latest(collected.registry).decode()
