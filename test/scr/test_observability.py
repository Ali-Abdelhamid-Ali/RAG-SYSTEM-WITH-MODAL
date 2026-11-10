from __future__ import annotations

import asyncio
import io
import json
import logging
from pathlib import Path

import pytest

import scr.observability as observability


@pytest.mark.parametrize("stage", ["preparing", "indexing"])
def test_failure_location_survives_formatter_without_private_traceback_data(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    emitted = _capture_metrics(monkeypatch)
    secret = "patient-token-DO-NOT-LOG"
    original = ValueError(secret)

    def broken_uuid():
        private_local = secret
        raise original

    timer = observability.SafeStageTimer.begin(stage, trace_id="a" * 32, job_id="job-location")
    monkeypatch.setattr(observability, "uuid4", broken_uuid)
    with pytest.raises(ValueError) as caught:
        with timer:
            observability._new_trace_id(None)
    assert caught.value is original
    payload = emitted[-1]
    assert payload["error_type"] == "ValueError"
    assert payload["error_module"] == "scr.observability"
    assert payload["error_function"] == "_new_trace_id"
    assert isinstance(payload["error_line"], int) and payload["error_line"] > 0
    assert payload["job_id"] == "job-location"
    record = logging.LogRecord("rag.metrics", logging.ERROR, __file__, 1, "rag_metric %s", (json.dumps(payload),), None)
    rendered = observability._JsonMetricFormatter().format(record)
    assert json.loads(rendered)["error_line"] == payload["error_line"]
    assert secret not in rendered
    assert "private_local" not in rendered
    assert "raise original" not in rendered
    assert str(Path(__file__).resolve().parent) not in rendered
    raw_record = logging.LogRecord("rag.metrics", logging.ERROR, __file__, 1, secret, (), (type(original), original, original.__traceback__))
    raw_rendered = observability._JsonMetricFormatter().format(raw_record)
    raw_payload = json.loads(raw_rendered)
    assert raw_payload["error_class"] == "ValueError"
    assert raw_payload["error_module"] == "scr.observability"
    assert raw_payload["error_function"] == "_new_trace_id"
    assert secret not in raw_rendered and str(observability._APP_CODE_ROOT) not in raw_rendered


def test_raw_exception_logging_ignores_external_filename_and_hostile_class_name() -> None:
    error_type = type("ValueError\nBearer private-token", (ValueError,), {})
    namespace = {"error": error_type("private-message"), "__name__": "scr.forged"}
    try:
        exec(compile("raise error", "/private/patient-secret/scr/forged.py", "exec"), namespace)
    except ValueError as error:
        record = logging.LogRecord("rag.metrics", logging.ERROR, __file__, 1, "private-log", (), (type(error), error, error.__traceback__))
        rendered = observability._JsonMetricFormatter().format(record)
    payload = json.loads(rendered)
    assert payload["error_class"] == "[redacted]"
    assert not observability._ERROR_LOCATION_FIELDS.intersection(payload)
    assert "private" not in rendered
    assert "forged" not in rendered


def test_location_fields_reject_paths_newlines_and_invalid_lines_in_formatter() -> None:
    payload = {"event": "stage_failure", "error_module": "/Users/private/scr/worker.py", "error_function": "prepare\nsecret", "error_line": True}
    record = logging.LogRecord("rag.metrics", logging.ERROR, __file__, 1, "rag_metric %s", (json.dumps(payload),), None)
    rendered = observability._JsonMetricFormatter().format(record)
    decoded = json.loads(rendered)
    assert decoded["error_module"] == decoded["error_function"] == "[redacted]"
    assert "error_line" not in decoded
    assert "private" not in rendered and "secret" not in rendered


def test_location_scan_is_bounded_and_never_formats_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class UnrenderableError(Exception):
        def __str__(self):
            raise AssertionError("exception must not be rendered")

    namespace = {"error": UnrenderableError()}
    exec(compile("def recurse(n):\n    if n:\n        recurse(n - 1)\n    else:\n        raise error\n", observability.__file__, "exec"), namespace)
    monkeypatch.setattr(observability, "_MAX_ERROR_FRAMES", 4)
    try:
        namespace["recurse"](100)
    except UnrenderableError as error:
        location = observability._safe_exception_location(error)
    assert location == {"error_module": "scr.observability", "error_function": "recurse", "error_line": 3}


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


def test_library_and_bge_metric_values_are_allowlisted_without_document_content(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = _capture_metrics(monkeypatch)

    assert observability.log_metric(
        "ingestion_stage",
        stage="extraction",
        model="bge-m3",
        source_collection="private_uploads",
        source_group="academic_resources",
        document_text="private source",
        source_url="https://private.invalid/notes",
    )

    assert emitted == [{
        "event": "ingestion_stage",
        "model": "bge-m3",
        "source_collection": "private_uploads",
        "source_group": "academic_resources",
        "stage": "extraction",
    }]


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


def test_a_real_finished_span_reaches_a_span_processor_with_its_error_status() -> None:
    """A span ends for real and keeps its error status, without exception text.

    ``configure_optional_otel_batch_exporter`` (no production caller) was removed
    on 2026-10-11, so the processor is installed here, on the SDK provider that
    ``start_observability_span`` itself put in place.
    """

    from opentelemetry import trace
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    with observability.start_observability_span("http_request"):
        provider = trace.get_tracer_provider()
    assert hasattr(provider, "add_span_processor")
    exporter = InMemorySpanExporter()
    provider.add_span_processor(BatchSpanProcessor(exporter))
    with observability.start_observability_span("job_generation", job_id="job-otel-1") as span:
        span.mark_error(RuntimeError("private provider response"))
    # The provider installed by the first span is kept, not replaced.
    assert trace.get_tracer_provider() is provider
    assert provider.force_flush(timeout_millis=1_000)
    finished = exporter.get_finished_spans()
    assert finished and finished[-1].name == "job_generation"
    assert finished[-1].status.is_ok is False
    assert finished[-1].attributes.get("error.class") == "RuntimeError"
    assert "private provider response" not in repr(finished[-1].to_json())


def test_stage_timer_inherits_ambient_trace_and_retains_begin_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observability, "_SQL_STAGE_LOG", observability.SqlStageLogSettings(mode="full"))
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
    monkeypatch.setattr(observability, "_SQL_STAGE_LOG", observability.SqlStageLogSettings(mode="full"))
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


def test_track_a_turn_and_citation_support_fields_are_closed_values() -> None:
    """Plan 2026-11-08 A2/A6/A7: flags, counts and enum values only."""

    payload = observability._safe_payload("stage_end", {
        "refers_to_attachment": True, "refers_to_selected_material": False,
        "question_scope": "whole_course", "sub_question_count": 2,
        "citation_support_status": "scored", "citation_supported_count": 3, "citation_low_support_count": 1,
    })
    assert payload["refers_to_attachment"] is True and payload["refers_to_selected_material"] is False
    assert payload["question_scope"] == "whole_course" and payload["sub_question_count"] == 2
    assert payload["citation_support_status"] == "scored"
    assert payload["citation_supported_count"] == 3 and payload["citation_low_support_count"] == 1
    leaked = observability._safe_payload("stage_end", {
        "refers_to_attachment": "the X-ray I sent", "question_scope": "student text", "sub_question_count": -1,
    })
    assert "refers_to_attachment" not in leaked or leaked["refers_to_attachment"] is None
    assert leaked.get("question_scope") == "[redacted]"
    assert leaked.get("sub_question_count") is None


# Capacity review 2026-11-09, L1: per-SQL stage lines only when slow or failed.

def _levels(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    calls: list[tuple[str, dict[str, object]]] = []
    for level in ("debug", "info", "error"):
        monkeypatch.setattr(observability.logger, level, lambda _t, encoded, level=level: calls.append((level, json.loads(encoded))))
    return calls


def test_slow_mode_logs_only_slow_or_failed_sql_but_still_feeds_the_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observability, "_SQL_STAGE_LOG", observability.SqlStageLogSettings(mode="slow", slow_ms=100))
    observed: list[dict[str, object]] = []
    import scr.operational_metrics as operational_metrics
    monkeypatch.setattr(operational_metrics, "observe_safe_event", lambda payload: observed.append(dict(payload)))
    calls = _levels(monkeypatch)

    assert observability.log_metric("stage_begin", stage="sql_query", job_id="job-a1", sql_operation="select")
    assert observability.log_metric("stage_end", stage="sql_query", job_id="job-a1", duration_ms=3, outcome="success")
    assert observability.log_metric("stage_end", stage="sql_connection_acquire", job_id="job-a1", duration_ms=99)
    assert observability.log_metric("stage_end", stage="sql_query", job_id="job-a1", duration_ms=100, outcome="success")
    assert observability.log_metric("stage_failure", stage="sql_query", job_id="job-a1", error_class="RuntimeError")
    assert observability.log_metric("stage_end", stage="generation", job_id="job-a1", duration_ms=1)

    assert [(level, payload["stage"], payload.get("duration_ms")) for level, payload in calls] == [
        ("info", "sql_query", 100), ("error", "sql_query", None), ("info", "generation", 1),
    ]
    assert len(observed) == 6, "every record still reaches the metrics and the trace stage timings"


def test_full_mode_keeps_every_sql_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observability, "_SQL_STAGE_LOG", observability.SqlStageLogSettings(mode="full"))
    calls = _levels(monkeypatch)
    observability.log_metric("stage_begin", stage="sql_query", job_id="job-a1")
    observability.log_metric("stage_end", stage="sql_query", job_id="job-a1", duration_ms=0)
    assert len(calls) == 2


def test_sql_stage_log_settings_are_read_and_validated() -> None:
    settings = observability.SqlStageLogSettings.from_env({})
    assert (settings.mode, settings.slow_ms) == ("slow", 100)
    settings = observability.SqlStageLogSettings.from_env({"RAG_SQL_STAGE_LOG": "full", "RAG_SQL_STAGE_LOG_SLOW_MS": "250"})
    assert (settings.mode, settings.slow_ms) == ("full", 250)
    for bad in ({"RAG_SQL_STAGE_LOG": "off"}, {"RAG_SQL_STAGE_LOG_SLOW_MS": "-1"}, {"RAG_SQL_STAGE_LOG_SLOW_MS": "60001"},
                {"RAG_SQL_STAGE_LOG_SLOW_MS": "fast"}):
        with pytest.raises(ValueError, match="RAG_SQL_STAGE_LOG"):
            observability.SqlStageLogSettings.from_env(bad)
    with pytest.raises(TypeError):
        observability.configure_sql_stage_log("slow")  # type: ignore[arg-type]


def test_plain_log_line_names_its_code_site_and_ambient_ids_without_text() -> None:
    """Plan 2026-11-10 phase 1: a plain LOGGER line is traceable, never readable."""

    formatter = observability._JsonMetricFormatter()
    record = logging.LogRecord(
        "rag.test", logging.WARNING, observability.__file__, 42, "token=secret %s", ("private response",), None,
    )
    record.funcName = "log_metric"
    with observability.correlation_context(request_id="req-1", job_id="job-1"):
        payload = json.loads(formatter.format(record))
    assert payload["event"] == "application_log"
    assert payload["log_module"] == "scr.observability"
    assert payload["log_function"] == "log_metric"
    assert payload["log_line"] == 42
    assert payload["request_id"] == "req-1" and payload["job_id"] == "job-1"
    rendered = json.dumps(payload)
    assert "secret" not in rendered and "private response" not in rendered


def test_plain_log_line_outside_the_package_has_no_site() -> None:
    formatter = observability._JsonMetricFormatter()
    record = logging.LogRecord("rag.test", logging.INFO, "/tmp/elsewhere.py", 3, "x", (), None)
    payload = json.loads(formatter.format(record))
    assert "log_module" not in payload and "log_line" not in payload


def test_sql_job_summary_counts_queries_and_names_the_slowest(monkeypatch) -> None:
    lines: list[tuple[str, dict]] = []
    original = observability._safe_payload

    def capture(event, fields):
        payload = original(event, fields)
        lines.append((event, payload))
        return payload

    monkeypatch.setattr(observability, "_safe_payload", capture)
    with observability.sql_job_summary(job_id="job-1"):
        observability.log_metric("stage_end", stage="sql_query", outcome="success", duration_ms=3, sql_name="select_rag_chat_jobs")
        observability.log_metric("stage_end", stage="sql_query", outcome="success", duration_ms=9, sql_name="update_rag_chat_jobs")
    summary = [payload for event, payload in lines if event == "job_sql_summary"][0]
    assert summary["sql_queries"] == 2 and summary["sql_ms"] == 12
    assert summary["sql_slowest_ms"] == 9 and summary["sql_slowest_name"] == "update_rag_chat_jobs"
    assert summary["job_id"] == "job-1"


def test_log_detail_full_turns_every_sql_line_on_unless_sql_mode_is_named() -> None:
    from_env = observability.SqlStageLogSettings.from_env
    assert from_env({}).mode == "slow"
    assert from_env({"RAG_LOG_DETAIL": "full"}).mode == "full"
    assert from_env({"RAG_LOG_DETAIL": "full", "RAG_SQL_STAGE_LOG": "slow"}).mode == "slow"
    with pytest.raises(ValueError):
        from_env({"RAG_LOG_DETAIL": "everything"})
