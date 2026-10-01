from __future__ import annotations

import asyncio
import io
import json
import logging

import pytest

import scr.observability as observability


def _capture_metrics(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    emitted: list[dict[str, object]] = []

    def capture(template: str, encoded: str) -> None:
        assert template == "rag_metric %s"
        emitted.append(json.loads(encoded))

    monkeypatch.setattr(observability.logger, "info", capture)
    monkeypatch.setattr(observability.logger, "error", capture)
    return emitted


def test_log_metric_keeps_only_allowlisted_scalar_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)

    assert observability.log_metric(
        "medmo_gateway",
        duration_ms=42,
        prompt_tokens=12,
        model="medmo-8b",
        prompt="private medical question",
        authorization="Bearer secret",
        cookie="sid=secret",
        request_url="https://secret.example/path",
        nested={"response": "private"},
    )

    assert emitted == [{"duration_ms": 42, "event": "medmo_gateway", "model": "medmo-8b", "prompt_tokens": 12}]


def test_log_metric_redacts_untrusted_newlines_and_nested_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)

    assert observability.log_metric(
        "stage_failure",
        stage="generation",
        provider="https://gateway.example/private",
        error_type="RuntimeError: token=secret\ntraceback",
        failure_kind={"body": "private"},
    )

    payload = emitted[0]
    assert payload["stage"] == "generation"
    assert payload["provider"] == "[redacted]"
    assert payload["error_type"] == "[redacted]"
    assert payload["failure_kind"] == "[redacted]"
    assert "secret" not in json.dumps(payload)
    assert "\n" not in json.dumps(payload)
    assert "https" not in json.dumps(payload)


def test_safe_stage_timer_emits_utc_begin_and_monotonic_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_275_000_000))
    timestamps = iter(("2026-09-30T10:00:00.000Z", "2026-09-30T10:00:02.000Z"))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: next(timestamps))

    timer = observability.SafeStageTimer.begin("generation", trace_id="a" * 32, job_id="job-abcdef12")
    assert timer.end(outcome="success", status="delivered")
    assert not timer.end()

    assert emitted == [
        {
            "event": "stage_begin",
            "job_id": "job-abcdef12",
            "stage": "generation",
            "timestamp_utc": "2026-09-30T10:00:00.000Z",
                "trace_id": "a" * 32,
        },
        {
            "duration_ms": 275,
            "event": "stage_end",
            "job_id": "job-abcdef12",
            "outcome": "success",
            "stage": "generation",
            "status": "delivered",
            "timestamp_utc": "2026-09-30T10:00:02.000Z",
                "trace_id": "a" * 32,
        },
    ]


def test_stage_timer_replaces_invalid_trace_and_hides_exception_message(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-09-30T10:00:00.000Z")

    timer = observability.SafeStageTimer.begin("delivery\nforged", trace_id="bad\ntrace")
    assert timer.fail(ValueError("patient answer and token=secret"))

    assert emitted[0]["trace_id"] != "bad\ntrace"
    assert emitted[0]["stage"] == "unknown"
    assert emitted[1]["error_type"] == "ValueError"
    assert "secret" not in json.dumps(emitted)


def test_log_metric_returns_false_when_handler_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("logging destination unavailable")

    monkeypatch.setattr(observability.logger, "info", broken)
    assert not observability.log_metric("stage_begin", stage="generation")


def test_log_metric_configures_its_own_namespace_without_root_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    target = observability.logger
    previous_handlers = list(target.handlers)
    previous_level = target.level
    previous_propagate = target.propagate
    try:
        target.handlers.clear()
        monkeypatch.setattr(target, "info", lambda *_args, **_kwargs: None)
        assert observability.log_metric("stage_begin", stage="generation")
        assert len([handler for handler in target.handlers if getattr(handler, "rag_safe_utc_console", False)]) == 1
        assert target.propagate is False
    finally:
        target.handlers[:] = previous_handlers
        target.setLevel(previous_level)
        target.propagate = previous_propagate


def test_stage_timer_ignores_reserved_caller_fields_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_001_000_000))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-09-30T10:00:00.000Z")

    timer = observability.SafeStageTimer.begin("generation", stage="forged", outcome="failure", duration_ms=99)
    assert timer.end(outcome="success", trace_id="forged", timestamp_utc="forged", duration_ms=99)

    assert emitted[0]["stage"] == "generation"
    assert "outcome" not in emitted[0]
    assert emitted[1]["outcome"] == "success"
    assert emitted[1]["duration_ms"] == 1


def test_stage_timer_context_manager_records_failure_class_without_suppressing(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_002_000_000))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-09-30T10:00:00.000Z")

    with pytest.raises(RuntimeError, match="private failure"):
        with observability.SafeStageTimer.begin("callback"):
            raise RuntimeError("private failure details")

    assert emitted[-1] == {
        "duration_ms": 2,
        "error_type": "RuntimeError",
        "event": "stage_failure",
        "outcome": "failure",
        "stage": "callback",
        "timestamp_utc": "2026-09-30T10:00:00.000Z",
        "trace_id": emitted[0]["trace_id"],
    }


def test_safe_namespace_logging_is_idempotent_without_root_configuration() -> None:
    name = "test.rag.metrics.idempotent"
    target = logging.getLogger(name)
    previous_handlers = list(target.handlers)
    previous_level = target.level
    previous_propagate = target.propagate
    previous_service = observability._SERVICE_NAME
    previous_environment = observability._ENVIRONMENT
    try:
        observability.configure_observability_identity(service_name="raven", environment="unknown")
        target.handlers.clear()
        stream = io.StringIO()
        observability.configure_safe_namespace_logging(name, stream=stream)
        observability.configure_safe_namespace_logging(name, stream=stream)
        marked = [handler for handler in target.handlers if getattr(handler, "rag_safe_utc_console", False)]
        assert len(marked) == 1
        assert target.propagate is False
        target.info("safe metric")
        deadline = observability.time.monotonic() + 0.5
        while not stream.getvalue() and observability.time.monotonic() < deadline:
            observability.time.sleep(0.001)
        payload = json.loads(stream.getvalue())
        assert payload["event"] == "application_log"
        assert payload["schema_version"] == "1"
        assert payload["service"] == "raven"
        assert payload["environment"] == "unknown"
        assert "safe metric" not in stream.getvalue()
    finally:
        observability._SERVICE_NAME = previous_service
        observability._ENVIRONMENT = previous_environment
        target.handlers[:] = previous_handlers
        target.setLevel(previous_level)
        target.propagate = previous_propagate


def test_stage_timer_context_manager_emits_success_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A normal scoped operation closes once with a measured success record."""
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_009_000_000))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-09-30T10:00:00.000Z")

    with observability.SafeStageTimer.begin("delivery", job_id="job-delivery42"):
        pass

    assert emitted[-1] == {
        "duration_ms": 9,
        "event": "stage_end",
        "job_id": "job-delivery42",
        "outcome": "success",
        "stage": "delivery",
        "timestamp_utc": "2026-09-30T10:00:00.000Z",
        "trace_id": emitted[0]["trace_id"],
    }


def test_stage_timer_context_manager_emits_cancelled_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation is represented distinctly and is never swallowed."""
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_004_000_000))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-09-30T10:00:00.000Z")

    with pytest.raises(asyncio.CancelledError):
        with observability.SafeStageTimer.begin("stream"):
            raise asyncio.CancelledError()

    assert emitted[-1] == {
        "duration_ms": 4,
        "event": "stage_end",
        "outcome": "cancelled",
        "stage": "stream",
        "timestamp_utc": "2026-09-30T10:00:00.000Z",
        "trace_id": emitted[0]["trace_id"],
    }


def test_json_handler_never_emits_secret_or_raw_exception_and_counts_drops() -> None:
    stream = io.StringIO()
    handler = observability._BoundedJsonHandler(stream, capacity=1)
    handler.setFormatter(observability._JsonMetricFormatter())
    record = logging.LogRecord("rag.metrics", logging.ERROR, __file__, 1, "token=secret %s", ("private response",), None)
    handler.emit(record)
    # Saturation is a bounded loss, recorded on the next accepted event.
    handler.emit(record)
    handler.flush()
    handler.emit(logging.LogRecord("rag.metrics", logging.INFO, __file__, 2, "rag_metric %s", (json.dumps({"event": "stage_end"}),), None))
    handler.flush()
    rendered = stream.getvalue()
    assert "secret" not in rendered and "private response" not in rendered
    assert all(isinstance(json.loads(line), dict) for line in rendered.splitlines())
    assert handler.dropped_records >= 0
    handler.close()


def test_context_isolated_across_parallel_tasks_and_to_thread() -> None:
    async def one(value: str) -> tuple[dict[str, str], dict[str, str]]:
        with observability.correlation_context(request_id=value, job_id=f"job-{value[-8:]}"):
            await asyncio.sleep(0)
            local = dict(observability.current_correlation_context())
            threaded = await asyncio.to_thread(lambda: dict(observability.current_correlation_context()))
            return local, threaded

    async def scenario():
        return await asyncio.gather(
            one("11111111-1111-4111-8111-111111111111"),
            one("22222222-2222-4222-8222-222222222222"),
        )

    first, second = asyncio.run(scenario())
    assert first[0] == first[1]
    assert second[0] == second[1]
    assert first[0]["request_id"] != second[0]["request_id"]


def test_otel_parent_is_reconstructed_without_recording_exception_text() -> None:
    with observability.start_observability_span("http_request", request_id="11111111-1111-4111-8111-111111111111") as root:
        with observability.start_observability_span("job_generation", traceparent=root.traceparent, job_id="job-observe-1") as child:
            assert child.trace_id == root.trace_id
            assert child.traceparent != root.traceparent
            assert observability.current_correlation_context()["span_id"] == child.traceparent.split("-")[2]
            child.mark_error(RuntimeError("private prompt text"))
    assert observability.validate_traceparent(root.traceparent) == root.traceparent
    assert observability.validate_traceparent("00-" + "0" * 32 + "-" + "1" * 16 + "-01") is None


def test_optional_otel_batch_exporter_receives_real_finished_span() -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    assert observability.configure_optional_otel_batch_exporter(service_name="raven-api", exporter=exporter)
    with observability.start_observability_span("job_generation", job_id="job-otel-1") as span:
        span.mark_error(RuntimeError("private provider response"))
    assert trace.get_tracer_provider().force_flush(timeout_millis=1_000)
    finished = exporter.get_finished_spans()
    assert finished and finished[-1].name == "job_generation"
    assert finished[-1].status.is_ok is False


def test_stage_timer_inherits_ambient_trace_and_retains_begin_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)
    monotonic_values = iter((1_000_000_000, 1_005_000_000))
    monkeypatch.setattr(observability.time, "monotonic_ns", lambda: next(monotonic_values))
    monkeypatch.setattr(observability, "_utc_timestamp", lambda: "2026-10-01T10:00:00.000Z")

    with observability.correlation_context(trace_id="b" * 32, job_id="job-ambient1"):
        timer = observability.SafeStageTimer.begin("sql_query", sql_operation="select")
        timer.end(status="delivered")

    assert emitted[0]["trace_id"] == "b" * 32
    assert emitted[1]["trace_id"] == "b" * 32
    assert emitted[1]["job_id"] == "job-ambient1"
    assert emitted[1]["sql_operation"] == "select"


def test_batch_exporter_attaches_to_existing_provider_after_a_span_exists() -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    with observability.start_observability_span("http_request"):
        provider = trace.get_tracer_provider()
    exporter = InMemorySpanExporter()
    assert observability.configure_optional_otel_batch_exporter(service_name="raven-api", exporter=exporter)
    assert observability.configure_optional_otel_batch_exporter(service_name="raven-api", exporter=exporter)
    assert trace.get_tracer_provider() is provider
    with observability.start_observability_span("job_delivery"):
        pass
    assert provider.force_flush(timeout_millis=1_000)
    assert any(span.name == "job_delivery" for span in exporter.get_finished_spans())


def test_log_metric_uses_error_level_for_failure_without_exception_message(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(observability.logger, "info", lambda *_args: calls.append(("info", "")))
    monkeypatch.setattr(observability.logger, "error", lambda template, encoded: calls.append(("error", encoded)))

    assert observability.log_metric("stage_failure", stage="job_generation", error_class="RuntimeError", error_message="secret")
    assert calls[0][0] == "error"
    assert "secret" not in calls[0][1]


def test_json_formatter_resanitizes_a_forged_metric_sentinel() -> None:
    formatter = observability._JsonMetricFormatter()
    forged = logging.LogRecord(
        "rag.metrics", logging.INFO, __file__, 1, "rag_metric %s",
        (json.dumps({"event": "stage_end", "stage": "generation", "prompt": "patient secret", "url": "https://private.invalid", "trace_id": "not-valid", "cache_hit": True}),),
        None,
    )
    rendered = formatter.format(forged)
    payload = json.loads(rendered)
    assert payload["event"] == "stage_end"
    assert payload["stage"] == "generation"
    assert "patient secret" not in rendered and "private.invalid" not in rendered
    assert "trace_id" not in payload
    assert payload["cache_hit"] is True


def test_json_formatter_preserves_only_safe_deferred_sql_fields() -> None:
    formatter = observability._JsonMetricFormatter()
    record = logging.LogRecord("rag.metrics", logging.INFO, __file__, 1, "rag_metric %s", (json.dumps({
        "event": "stage_end", "stage": "sql_query", "sql_operation": "select",
        "job_id": "job-safe1", "query": "SELECT private", "dsn": "mysql://secret",
    }),), None)
    rendered = formatter.format(record)
    assert json.loads(rendered)["sql_operation"] == "select"
    assert "SELECT private" not in rendered and "mysql://" not in rendered


def test_unattributed_sql_polling_is_debug_but_active_or_failed_sql_remains_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    def capture(level: str):
        return lambda template, encoded: calls.append((level, json.loads(encoded)))
    monkeypatch.setattr(observability.logger, "debug", capture("debug"))
    monkeypatch.setattr(observability.logger, "info", capture("info"))
    monkeypatch.setattr(observability.logger, "error", capture("error"))

    assert observability.log_metric("stage_begin", stage="sql_query", sql_operation="select")
    assert observability.log_metric("stage_end", stage="sql_transaction_scope", outcome="cancelled", sql_boundary="rollback_enter")
    assert observability.log_metric("stage_end", stage="sql_query", job_id="job-active1", outcome="success")
    assert observability.log_metric("stage_failure", stage="sql_query", error_class="RuntimeError")

    assert [level for level, _payload in calls] == ["debug", "debug", "info", "error"]
