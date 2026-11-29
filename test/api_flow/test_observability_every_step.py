"""One real journey proves correlated JSON, stage spans and collector deltas.

api-flow-marker: observability-every-step-v1

MariaDB journeys use the production API/worker harness and skip honestly when
that guarded fixture is absent. Exporting remains in-process and offline.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
import logging
from uuid import uuid4

import httpx
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import generate_latest
import pytest

from scr import observability as obs, operational_metrics as metrics
from scr.telemetry import otel
from scr.telemetry.settings import OtelSettings
from scr.telemetry.stage_catalog import JOURNEYS

from . import _harness as h, _journey as j
from . import test_80_raven_rest_inbox as raven
from . import test_81_assistant_mobile as mobile
from . import test_82_raven_threads_and_files as threads


class Probe(logging.Handler):
    def __init__(self, collector, exporter):
        super().__init__()
        self.collector, self.exporter = collector, exporter
        self.lines = []
        self.formatter = obs._JsonMetricFormatter()
        self.before = {}

    def emit(self, record):
        self.lines.append(json.loads(self.format(record)))

    def mark(self):
        otel.get_provider().force_flush()
        self.exporter.clear()
        self.lines.clear()
        self.before = self.samples()

    def samples(self):
        return {(s.name, tuple(sorted(s.labels.items()))): s.value
                for metric in self.collector.registry.collect() for s in metric.samples}

    def verify(self, name, *, job_id=None):
        otel.get_provider().force_flush()
        contract = JOURNEYS[name]
        by_trace = defaultdict(list)
        for line in self.lines:
            if line.get("trace_id"):
                by_trace[line["trace_id"]].append(line)
        candidates = []
        for trace_id, lines in by_trace.items():
            relevant = lines if job_id is None else [line for line in lines if line.get("job_id") == str(job_id)]
            stages = {line.get("stage") for line in relevant if line.get("event") in {"stage_end", "stage_failure"}}
            if set(contract.required) <= stages and (job_id is None or any(line.get("job_id") == str(job_id) for line in lines)):
                candidates.append((trace_id, lines))
        assert candidates, {trace: sorted({line.get("stage", "-") for line in lines}) for trace, lines in by_trace.items()}
        trace_id, lines = candidates[0]
        spans = [s for s in self.exporter.get_finished_spans() if f"{s.context.trace_id:032x}" == trace_id]
        stage_spans = Counter(s.name for s in spans if s.instrumentation_scope.name == "rag.stages")
        assert set(contract.required) <= set(stage_spans)
        assert set(contract.roots) <= {s.name for s in spans}
        terminal = Counter(line["stage"] for line in lines if line.get("event") in {"stage_end", "stage_failure"})
        assert not (terminal - stage_spans), (terminal, stage_spans)
        # SQL detail can be suppressed in logs; exported spans still cover it.
        observed = set(stage_spans)
        assert observed <= set(contract.required + contract.conditional), observed
        active = [line for line in lines if line.get("job_id") and line.get("stage") in contract.required]
        assert active, name
        request_ids = {line["request_id"] for line in lines if line.get("request_id") and line.get("stage") in contract.required}
        assert len(request_ids) == 1, request_ids
        per_job = defaultdict(set)
        for line in active:
            assert line.get("request_id"), line
            per_job[line["job_id"]].add(line["request_id"])
        assert all(len(ids) == 1 for ids in per_job.values()), per_job
        for stage in contract.required:
            now = sum(value for (sample, labels), value in self.samples().items()
                      if sample == "rag_stage_events_total" and ("stage", stage) in labels)
            before = sum(value for (sample, labels), value in self.before.items()
                         if sample == "rag_stage_events_total" and ("stage", stage) in labels)
            assert now > before, stage
        exported = str([(dict(s.attributes), s.events, s.status.description) for s in spans])
        logs = json.dumps(self.lines, ensure_ascii=False)
        metric_text = generate_latest(self.collector.registry).decode()
        for content in (raven.QUESTION, j.PRIVATE_A_TEXT, threads.PRIVATE_NOTE, "PRIVATE OBSERVABILITY QUESTION 99221"):
            assert content not in logs + exported + metric_text
        assert all(set(s.attributes) <= {"outcome", "error_class", "error.class"} for s in spans)
        assert self.collector.registry.get_sample_value("rag_job_transitions_total", {"kind": "answer", "from": "none", "to": "pending", "failure_kind": "none"}) is not None or name in {"mobile_files", "library_index", "raven_file", "lms_sync"}


@pytest.fixture
def telemetry_probe(monkeypatch):
    otel.shutdown()
    exporter = InMemorySpanExporter()
    collector = metrics.StageMetrics()
    monkeypatch.setattr(metrics, "_metrics", collector)
    monkeypatch.setenv("RAG_METRICS_ENABLED", "false")  # no listener is needed
    monkeypatch.setenv("RAG_LOG_DETAIL", "full")
    otel.configure(OtelSettings(export="otlp", service_name="rag-flow-test"), exporter=exporter)
    obs.configure_safe_namespace_logging("rag.metrics")
    probe = Probe(collector, exporter)
    obs.logger.addHandler(probe)
    try:
        yield probe
    finally:
        obs.logger.removeHandler(probe)
        otel.shutdown()


def _drive(name, probe, start_api, world, tmp_path, monkeypatch):
    if name == "lms_sync":
        from .test_72_manual_upload_gate import test_the_lms_sync_runs_while_manual_uploads_are_closed
        probe.mark()
        test_the_lms_sync_runs_while_manual_uploads_are_closed(None, start_api, monkeypatch)
        return
    if name == "summary":
        from sqlalchemy import text
        from .test_60_first_question_fixes import _ask
        api = start_api("native", workers=True, env={"RAVEN_CHAT_MEMORY_TOKEN_BUDGET": "40", "RAVEN_ANSWER_MIN_COMPLETE_TOKENS": "0"})
        ctx = j.JourneyContext(api=api, runtime=api.runtime)
        j.bootstrap(ctx)
        probe.mark()
        _ask(ctx, "PRIVATE OBSERVABILITY QUESTION 99221")
        api.settle()
        with api.app.state.raven_chat_session_factory() as session:
            summary_id = session.execute(text("SELECT id FROM rag_chat_jobs WHERE kind='summary' ORDER BY accepted_at DESC LIMIT 1")).scalar_one()
        api.stop_workers()
        return summary_id
    if name == "library_index":
        api = start_api("native+library", workers=True)
        ctx = j.JourneyContext(api=api, runtime=api.runtime)
        j.bootstrap(ctx)
        probe.mark()
        j.ok(j.upload(ctx, path="/v1/data/documents", purpose=j.LIB, owner=h.STUDENT_A,
                      fields={"course_ref": h.COURSE_REF, "idempotency_key": j.key("obs")},
                      filename="notes.txt", content=j.PRIVATE_A_TEXT.encode()), 202)
    elif name.startswith("mobile_"):
        if name == "mobile_image":
            from scr.integrations.frappe_rest import composition
            mobile._MemoryImages.values = {}
            monkeypatch.setattr(composition, "mobile_image_store", lambda _settings, *, redis_url: mobile._MemoryImages(redis_url))
        ctx = mobile._mobile(start_api, world, tmp_path)
        probe.mark()
        if name == "mobile_files":
            j.mobile_data(j.mobile_upload(ctx, token=ctx.ids["mobile_token"], course=raven.LMS_COURSE,
                                         request_id=str(uuid4()), files=[("notes.txt", j.PRIVATE_A_TEXT.encode(), "text/plain")]), 202)
        elif name == "mobile_image":
            request = httpx.Request("POST", "http://multipart.invalid/", data={
                "question": "PRIVATE OBSERVABILITY QUESTION 99221", "request_id": str(uuid4()),
            }, files={"image": ("diagram.png", mobile._png(), "image/png")})
            j.mobile_data(j.mobile_call(ctx, "POST", "/v1/assistant/ask", token=ctx.ids["mobile_token"],
                                       body=request.read(), content_type=request.headers["content-type"]))
        else:
            extra = {"course": None, "material": "none"} if name == "mobile_text" else {"material": "selection", "lessons": [raven.LMS_LESSON]} if name == "mobile_selection" else {}
            mobile._ask(ctx, **extra)
    else:
        ctx = raven._world(start_api, world, tmp_path)
        if name != "raven_command":
            threads._choose_the_course(ctx)
        root = None
        if name == "raven_thread":
            root, _ = raven._ask(ctx, raven.QUESTION)
        probe.mark()
        if name == "raven_file":
            ctx.api.world.frappe.post_file(ctx.api.world.frappe.dm(h.STUDENT_A), h.STUDENT_A, "/private/files/obs.txt", threads.PRIVATE_NOTE.encode())
            assert ctx.api.poll_inbox().files_staged == 1
        elif name == "raven_thread":
            ctx.api.world.frappe.post(ctx.api.world.frappe.thread(root), h.STUDENT_A, raven.QUESTION)
            assert ctx.api.poll_inbox().accepted == 1
        else:
            raven._ask(ctx, "/مواد" if name == "raven_command" else raven.QUESTION)
    ctx.api.settle()
    ctx.api.stop_workers()


@pytest.mark.parametrize("journey", tuple(JOURNEYS))
def test_every_journey_emits_its_catalogue_with_correlated_ids_and_metrics(
    telemetry_probe, db, start_api, api_flow_world, tmp_path, monkeypatch, journey,
):
    job_id = _drive(journey, telemetry_probe, start_api, api_flow_world, tmp_path, monkeypatch)
    telemetry_probe.verify(journey, job_id=job_id)


def test_http_red_and_privacy_without_database(telemetry_probe, start_api):
    api = start_api("native")
    telemetry_probe.mark()
    assert api.call("GET", "/v1/health/chat/live").status_code == 200
    assert api.call("GET", "/PRIVATE-QUESTION-99221").status_code == 404
    collector = telemetry_probe.collector
    labels = {"method": "GET", "route": "/v1/health/chat/live", "status_class": "2xx"}
    assert collector.registry.get_sample_value("rag_http_requests_total", labels) == 1
    assert collector.registry.get_sample_value("rag_http_request_duration_seconds_count", labels) == 1
    assert collector.registry.get_sample_value("rag_http_errors_total", {"method": "GET", "route": "unknown", "status_class": "4xx"}) == 1
    otel.get_provider().force_flush()
    assert any(s.name == "http_request" for s in telemetry_probe.exporter.get_finished_spans())
    assert "PRIVATE-QUESTION-99221" not in json.dumps(telemetry_probe.lines) + generate_latest(collector.registry).decode()
