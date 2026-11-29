"""Offline exporter, lineage, sampling, bounds and privacy contracts."""
from __future__ import annotations

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from scr import observability as obs
from scr.telemetry import otel
from scr.telemetry.settings import OtelSettings


@pytest.fixture
def exported():
    otel.shutdown()
    exporter = InMemorySpanExporter()
    otel.configure(OtelSettings(export="otlp", service_name="rag-test"), exporter=exporter)
    yield exporter
    otel.shutdown()


def test_stage_spans_survive_durable_worker_and_gateway_handoffs_without_content(exported):
    secret = "PRIVATE student question and answer 112233"
    with obs.start_observability_span("http_request", request_id="req-1") as api:
        with obs.SafeStageTimer.begin("metadata_event", trace_id="request-uuid-from-legacy-adapter") as timer:
            assert timer.trace_id == api.trace_id
        with obs.SafeStageTimer.begin("job_accept", job_id="job-1", question=secret):
            parent = obs.outbound_trace_headers()["traceparent"]
    with obs.start_observability_span("job_generation", traceparent=parent, request_id="req-1", job_id="job-1"):
        with obs.SafeStageTimer.begin("generation", answer=secret):
            outbound = obs.outbound_trace_headers()["traceparent"]
        with pytest.raises(ValueError):
            with obs.SafeStageTimer.begin("qdrant_query", question=secret):
                raise ValueError(secret)
    with obs.start_observability_span("gateway_request", traceparent=outbound):
        obs.log_metric("stage_end", stage="admission", outcome="success", duration_ms=12, question=secret)
    assert otel.get_provider().force_flush()
    spans = exported.get_finished_spans()
    assert {s.name for s in spans} >= {"job_accept", "generation", "qdrant_query", "admission"}
    assert {s.context.trace_id for s in spans} == {int(api.trace_id, 16)}
    assert secret not in str([(s.attributes, s.events, s.status.description, s.resource.attributes) for s in spans])
    assert all(not s.events for s in spans), "exceptions must never record their messages"
    failed = next(s for s in spans if s.name == "qdrant_query")
    assert dict(failed.attributes) == {"outcome": "failure", "error_class": "ValueError"}
    worker = next(s for s in spans if s.name == "job_generation")
    gateway = next(s for s in spans if s.name == "gateway_request")
    assert worker.parent.span_id == api.span.get_span_context().span_id
    assert gateway.parent.span_id == worker.context.span_id


def test_off_keeps_legacy_spans_and_events_without_new_stage_spans(monkeypatch):
    otel.shutdown()
    otel.configure(OtelSettings())
    assert otel.get_provider() is None
    seen = []
    monkeypatch.setattr(obs, "log_metric", lambda event, **fields: seen.append((event, fields)) or True)
    with obs.SafeStageTimer.begin("generation", trace_id="a" * 32, job_id="job-1"):
        pass
    assert [event for event, _ in seen] == ["stage_begin", "stage_end"]
    assert {fields["trace_id"] for _, fields in seen} == {"a" * 32}


def test_zero_sampling_keeps_propagation_but_exports_no_root_spans():
    otel.shutdown()
    exporter = InMemorySpanExporter()
    otel.configure(OtelSettings(export="otlp", sample_ratio=0), exporter=exporter)
    try:
        with obs.start_observability_span("http_request") as root:
            with obs.SafeStageTimer.begin("generation"):
                assert obs.validate_traceparent(obs.outbound_trace_headers()["traceparent"])
        assert int(root.traceparent.split("-")[3], 16) & 1 == 0
        with obs.SafeStageTimer.begin("indexing"):
            pass  # A timer without an ambient parent obeys root sampling too.
        otel.get_provider().force_flush()
        assert exporter.get_finished_spans() == ()
    finally:
        otel.shutdown()


@pytest.mark.parametrize("env", [
    {"RAG_OTEL_EXPORT": "bad"}, {"RAG_OTEL_SAMPLE_RATIO": "nan"},
    {"RAG_OTEL_SAMPLE_RATIO": "1.1"}, {"RAG_OTEL_SAMPLE_RATIO": "-0.1"},
    {"RAG_OTEL_MAX_QUEUE_SIZE": "10"}, {"RAG_OTEL_EXPORT_TIMEOUT_MS": "0"},
    {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://user:private@example.test"},
    {"OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.test:private-port"},
    {"OTEL_SERVICE_NAME": "student question"}, {"OTEL_EXPORTER_OTLP_PROTOCOL": "json"},
])
def test_invalid_settings_do_not_echo_values(env):
    with pytest.raises(ValueError, match="Invalid OTLP settings") as error:
        OtelSettings.from_env({"RAG_OTEL_EXPORT": "otlp", **env})
    assert not any(value in str(error.value) for value in env.values())


def test_off_ignores_unused_exporter_variables():
    settings = OtelSettings.from_env({"RAG_OTEL_EXPORT": "off", "RAG_OTEL_SAMPLE_RATIO": "invalid",
                                      "OTEL_SERVICE_NAME": "an unrelated service name",
                                      "OTEL_EXPORTER_OTLP_ENDPOINT": "invalid://unused"})
    assert settings == OtelSettings()


def test_settings_protocol_and_queue_bounds_are_read_at_edge(exported, monkeypatch):
    settings = OtelSettings.from_env({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.test:4318", "RAG_OTEL_EXPORT": "otlp", "RAG_OTEL_MAX_QUEUE_SIZE": "64", "RAG_OTEL_MAX_EXPORT_BATCH_SIZE": "8"})
    assert settings.protocol == "http/protobuf"
    assert (settings.max_queue_size, settings.max_export_batch_size) == (64, 8)
    monkeypatch.setenv("RAG_OTEL_SAMPLE_RATIO", "invalid")
    with obs.SafeStageTimer.begin("generation"):
        pass  # no environment read inside the timing path
    otel.get_provider().force_flush()
    assert exported.get_finished_spans()
    assert "collector.test" not in repr(settings)


def test_cancellation_is_a_single_terminal_span(exported):
    import asyncio
    with pytest.raises(asyncio.CancelledError):
        with obs.SafeStageTimer.begin("generation") as timer:
            raise asyncio.CancelledError()
    assert timer.end() is False
    otel.get_provider().force_flush()
    [span] = exported.get_finished_spans()
    assert span.attributes["outcome"] == "cancelled"


def test_real_gateway_keeps_authenticated_request_job_and_trace_ids(exported):
    import httpx
    from fastapi.testclient import TestClient
    from scr.gpu_modal.gateway.app import create_app
    from test.scr.gpu_modal.gateway.test_app import _gateway_settings, _auth_headers, _RecordingTransport, _ByteStream
    from scr.operational_metrics import add_safe_event_observer, remove_safe_event_observer

    events = []
    add_safe_event_observer(events.append)
    try:
        with obs.start_observability_span("job_generation", request_id="req-1", job_id="job-1") as worker:
            headers = dict(obs.outbound_trace_headers())
        assert headers["x-rag-job-id"] == "job-1"
        assert headers["x-rag-request-id"] == "req-1"
        transport = _RecordingTransport([
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_ByteStream([b"data: [DONE]\n\n"])),
        ])
        with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
            assert client.get("/health", headers=headers).status_code == 401
            result = client.post("/v1/chat/completions", headers={**_auth_headers(), **headers},
                                 json={"messages": [{"role": "user", "content": "PRIVATE STUDENT QUESTION"}], "stream": True})
        assert result.status_code == 200
        otel.get_provider().force_flush()
        relevant = [event for event in events if event.get("stage") in {"admission", "stream_closed"} and event.get("event") in {"stage_end", "stage_failure"}]
        assert relevant
        assert all((event.get("trace_id"), event.get("request_id"), event.get("job_id")) == (worker.trace_id, "req-1", "job-1") for event in relevant)
        assert all(request.headers["x-rag-job-id"] == "job-1" for request in transport.requests)
        assert "PRIVATE STUDENT QUESTION" not in str(events)
        gateway = next(span for span in exported.get_finished_spans() if span.name == "gateway_request")
        assert gateway.parent.span_id == worker.span.get_span_context().span_id
    finally:
        remove_safe_event_observer(events.append)


@pytest.mark.parametrize("protocol,endpoint,expected", [
    ("grpc", "http://collector.test:4317", "http://collector.test:4317"),
    ("http/protobuf", "http://collector.test:4318", "http://collector.test:4318/v1/traces"),
    ("http/protobuf", "https://collector.test/v1/traces", "https://collector.test/v1/traces"),
])
def test_otlp_transport_receives_typed_timeout_and_endpoint(monkeypatch, protocol, endpoint, expected):
    import sys
    from types import ModuleType
    otel.shutdown()
    module_name = f"opentelemetry.exporter.otlp.proto.{'grpc' if protocol == 'grpc' else 'http'}.trace_exporter"
    module = ModuleType(module_name)
    calls = []
    def factory(**kwargs):
        calls.append(kwargs)
        return InMemorySpanExporter()
    module.OTLPSpanExporter = factory
    monkeypatch.setitem(sys.modules, module_name, module)
    try:
        otel.configure(OtelSettings(export="otlp", protocol=protocol, endpoint=endpoint, export_timeout_ms=9000,
                                    max_queue_size=16, max_export_batch_size=4))
        assert calls[0]["endpoint"] == expected
        assert calls[0]["timeout"] == 9.0
        if protocol == "grpc":
            assert calls[0]["insecure"] is True
        provider = otel.get_provider()
        with obs.SafeStageTimer.begin("generation"):
            pass
        assert provider.force_flush()
    finally:
        otel.shutdown()


@pytest.mark.parametrize("fail_read", [False, True])
@pytest.mark.parametrize("worker_parent", [False, True])
def test_each_lms_service_run_emits_its_scope_and_real_steps(exported, monkeypatch, fail_read, worker_parent):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from scr import operational_metrics
    from scr.stores.library import lms_sync

    class Reader:
        def catalog_pages(self):
            if fail_read:
                raise RuntimeError("PRIVATE LMS CONTENT")
            yield SimpleNamespace(items=(), next_cursor=None)

    class Repository:
        def list_lms_nodes(self, **kwargs):
            return []
        def list_lms_linked_course_nodes(self, **kwargs):
            return []
        def list_lms_resources(self, **kwargs):
            return []
        def queue_lms_retitles(self, **kwargs):
            pass
        def pending_lms_retitles(self):
            return {}

    class Session:
        repository = Repository()
        def commit(self):
            pass
        def rollback(self):
            pass
        def close(self):
            pass

    # Persistence is the only fake: run the real catalogue reader, importer,
    # scope/withdrawal decisions and reindex step, even without MariaDB.
    monkeypatch.setattr(lms_sync, "LibraryRepository", lambda session: session.repository)
    service = lms_sync.LmsSyncService(reader=Reader(), session_factory=Session, originals=object())
    events = []
    operational_metrics.add_safe_event_observer(events.append)
    before = obs.current_correlation_context()
    scope = obs.start_observability_span("library_worker", request_id="req-sync", job_id="job-sync") if worker_parent else nullcontext()
    try:
        with scope as worker:
            for _ in range(2):
                if fail_read:
                    with pytest.raises(lms_sync.LmsSyncRejected):
                        service.run(None)
                else:
                    report = service.run(None)
                    assert report.catalogue_courses == report.staged == report.reindexed == 0
    finally:
        operational_metrics.remove_safe_event_observer(events.append)
    assert obs.current_correlation_context() == before
    assert otel.get_provider().force_flush()
    spans = exported.get_finished_spans()
    runs = [span for span in spans if span.name == "lms_sync_run"]
    assert len(runs) == 2 and len({span.context.span_id for span in runs}) == 2
    required = {"lms_sync", "lms_catalogue_read"} if fail_read else {"lms_sync", "lms_catalogue_read", "lms_catalogue_import", "lms_reindex"}
    for run in runs:
        steps = [span for span in spans if span.parent and span.parent.span_id == run.context.span_id]
        assert {span.name for span in steps} == required
        assert all(span.attributes["outcome"] == ("failure" if fail_read else "success") for span in steps)
        terminal = [event for event in events if event.get("event") in {"stage_end", "stage_failure"} and event.get("trace_id") == f"{run.context.trace_id:032x}"]
        assert {event["stage"] for event in terminal} == required
        assert all(event.get("request_id") for event in terminal)
        if worker_parent:
            assert run.parent.span_id == worker.span.get_span_context().span_id
            assert all((event["request_id"], event["job_id"]) == ("req-sync", "job-sync") for event in terminal)
        else:
            assert run.parent is None
    assert "PRIVATE LMS CONTENT" not in str(events) + str([(span.attributes, span.events, span.status.description) for span in spans])
