"""Bounded OTLP adapter; no auto-instrumentation or student attributes.

Stage events include terminal-only timings. These become backdated spans;
paired events retain a detached span, without changing application context.
"""
from __future__ import annotations

import atexit
from contextvars import ContextVar
from threading import Lock
import time
from typing import Any, Mapping, Protocol

from .settings import OtelSettings

__all__ = ["configure", "get_provider", "observe_stage", "shutdown"]


class SpanExporter(Protocol):
    def export(self, spans: Any) -> Any: ...
    def shutdown(self) -> None: ...


_provider: Any = None
_settings: OtelSettings | None = None
_lock = Lock()
_pending: ContextVar[tuple] = ContextVar("rag_pending_stage_spans", default=())
_MAX_PENDING = 128


def configure(settings: OtelSettings, *, exporter: SpanExporter | None = None) -> None:
    """Idempotent process setup; SDK global provider and LangSmith stay intact."""
    global _provider, _settings
    with _lock:
        if _settings == settings:
            return
        if _settings is not None:
            raise RuntimeError("OTLP already configured for this process")
        if settings.export == "off":
            return
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

        if exporter is None:
            if settings.protocol == "http/protobuf":
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                endpoint = settings.endpoint.rstrip("/")
                if not endpoint.endswith("/v1/traces"):
                    endpoint += "/v1/traces"
                exporter = OTLPSpanExporter(endpoint=endpoint, timeout=settings.export_timeout_ms / 1000)
            else:
                from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
                exporter = OTLPSpanExporter(endpoint=settings.endpoint, insecure=settings.endpoint.startswith("http://"), timeout=settings.export_timeout_ms / 1000)
        # Explicit resource avoids host/process/environment detectors.
        provider = TracerProvider(resource=Resource({"service.name": settings.service_name}), sampler=ParentBased(TraceIdRatioBased(settings.sample_ratio)))
        provider.add_span_processor(BatchSpanProcessor(
            exporter, max_queue_size=settings.max_queue_size,
            max_export_batch_size=settings.max_export_batch_size,
            schedule_delay_millis=settings.schedule_delay_ms,
            export_timeout_millis=settings.export_timeout_ms,
        ))
        _provider, _settings = provider, settings


def get_provider() -> Any:
    return _provider


def observe_stage(payload: Mapping[str, Any], *, traceparent: str | None = None) -> None:
    """Consume the existing safe payload; never record its opaque/free fields."""
    if _provider is None:
        return
    event, stage = payload.get("event"), payload.get("stage")
    if event not in {"stage_begin", "stage_end", "stage_failure"} or not stage:
        return
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    from opentelemetry.trace import Status, StatusCode

    trace_id = payload.get("trace_id")
    # Detached SQL timers can finish after the ambient scope moved on.
    # A matching traceparent is preferred; otherwise retain their own trace id.
    if trace_id and (not traceparent or traceparent.split("-")[1] != trace_id):
        from opentelemetry.context import Context
        decision = _provider.sampler.should_sample(Context(), int(trace_id, 16), stage)
        flags = "01" if decision.decision.is_sampled() else "00"
        traceparent = f"00-{trace_id}-0000000000000001-{flags}"
    parent = TraceContextTextMapPropagator().extract({"traceparent": traceparent}) if traceparent else None
    pending = _pending.get()
    now = time.time_ns()
    if event == "stage_begin":
        span = _provider.get_tracer("rag.stages").start_span(stage, context=parent, start_time=now)
        if len(pending) >= _MAX_PENDING:
            pending[0][2].end(end_time=now)
            pending = pending[1:]
        _pending.set((*pending, (stage, trace_id, span)))
        return
    match = next((i for i in range(len(pending) - 1, -1, -1) if pending[i][:2] == (stage, trace_id)), None)
    if match is None:
        duration = payload.get("duration_ms", 0)
        span = _provider.get_tracer("rag.stages").start_span(stage, context=parent, start_time=now - int(duration) * 1_000_000)
    else:
        span = pending[match][2]
        _pending.set(pending[:match] + pending[match + 1:])
    outcome = payload.get("outcome", "failure" if event == "stage_failure" else "success")
    span.set_attribute("outcome", outcome)
    error_class = payload.get("error_class") or payload.get("error_type")
    if error_class and error_class != "[redacted]":
        span.set_attribute("error_class", error_class)
    if outcome == "failure":
        span.set_status(Status(StatusCode.ERROR))
    span.end(end_time=now)


def shutdown() -> None:
    global _provider, _settings
    with _lock:
        if _provider is not None:
            _provider.shutdown()
        _provider, _settings = None, None
        _pending.set(())


atexit.register(shutdown)
