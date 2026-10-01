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

    timer = observability.SafeStageTimer.begin("generation", trace_id="trace_12345678", job_id="job-abcdef12")
    assert timer.end(outcome="success", status="delivered")
    assert not timer.end()

    assert emitted == [
        {
            "event": "stage_begin",
            "job_id": "job-abcdef12",
            "stage": "generation",
            "timestamp_utc": "2026-09-30T10:00:00.000Z",
            "trace_id": "trace_12345678",
        },
        {
            "duration_ms": 275,
            "event": "stage_end",
            "outcome": "success",
            "stage": "generation",
            "status": "delivered",
            "timestamp_utc": "2026-09-30T10:00:02.000Z",
            "trace_id": "trace_12345678",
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
    try:
        target.handlers.clear()
        stream = io.StringIO()
        observability.configure_safe_namespace_logging(name, stream=stream)
        observability.configure_safe_namespace_logging(name, stream=stream)
        marked = [handler for handler in target.handlers if getattr(handler, "rag_safe_utc_console", False)]
        assert len(marked) == 1
        assert target.propagate is False
        target.info("safe metric")
        assert "safe metric" in stream.getvalue()
    finally:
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
