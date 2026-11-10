"""Plan 2026-11-10 (phase 1): every Raven message and every Frappe call has one log line.

* ``raven_inbox_message``: one line per row a poll reads -- accepted (with its
  ``job_id``), ignored or refused (with its ``refusal_reason`` code) or failed.
* ``frappe_call``: one line per Frappe call -- its method as a code label, the
  duration, the status, the attempts and the error class; the circuit
  breaker's transitions too.
* ``stage_failure``: a failed poll, reconcile or cold-start step.

Each line is rendered by the production allowlist (``_safe_payload``), so a
field the allowlist drops is dropped here too, and no message text, channel
name or email may appear in any line.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import anyio
import pytest
from fastapi import HTTPException

from scr.integrations.frappe_rest.client import CircuitBreaker, CircuitOpen, _route_label
from scr.integrations.frappe_rest.errors import FrappeUnavailable
from scr.integrations.frappe_rest.inbox import InboxAcceptance, InboxUnavailable, RavenInboxService
from scr.integrations.frappe_rest.inbox_runtime import _refusal_code
from scr.observability import _safe_payload
from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, STUDENT, FakeFrappe
from test.scr.integrations.frappe_rest.test_inbox import _run, _world

#: Words of the fake conversation's questions and answer; none may reach a log line.
_PRIVATE_TEXT = ("القلب", "وظيفته", STUDENT, CHANNEL, "example.invalid")


class _Recorder:
    """Every ``log_metric`` call of the inbox and the client, as the production allowlist renders it."""

    def __init__(self) -> None:
        self.rendered: list[str] = []

    def __call__(self, event: str, **fields) -> bool:
        self.rendered.append(json.dumps(_safe_payload(event, fields), ensure_ascii=False, sort_keys=True))
        return True

    def clear(self) -> None:
        self.rendered.clear()


def _lines(recorder: _Recorder, event: str | None = None) -> list[dict]:
    found = [json.loads(text) for text in recorder.rendered]
    return [payload for payload in found if event is None or payload.get("event") == event]


def _no_private_text(recorder: _Recorder) -> None:
    rendered = "\n".join(recorder.rendered)
    for text in _PRIVATE_TEXT:
        assert text not in rendered, text


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    import scr.integrations.frappe_rest.client as client_module
    import scr.integrations.frappe_rest.inbox as inbox_module

    recorder = _Recorder()
    monkeypatch.setattr(inbox_module, "log_metric", recorder)
    monkeypatch.setattr(client_module, "log_metric", recorder)
    return recorder


# -- raven_inbox_message ------------------------------------------------------------


def test_an_accepted_message_has_a_line_with_its_job_id_and_an_ignored_one_its_reason(metrics) -> None:
    world = _world()
    world.acceptor.outcomes = [
        InboxAcceptance("accepted", reply_key="key-q1-0", job_state="pending",
                        job_id="7f1c2a3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"),
    ]
    _run(world.poller().poll_once)
    lines = {line["message_id"]: line for line in _lines(metrics, "raven_inbox_message")}
    assert set(lines) == {"q1", "q2", "img1"}, "one line for every row read, the image included"
    assert lines["q1"]["outcome"] == "success"
    assert lines["q1"]["job_id"] == "7f1c2a3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b"
    assert isinstance(lines["q1"]["duration_ms"], int)
    assert lines["img1"]["outcome"] == "cancelled" and lines["img1"]["refusal_reason"] == "attachment"
    assert "job_id" not in lines["img1"]
    _no_private_text(metrics)


def test_a_refused_message_carries_the_refusal_code_and_status(metrics) -> None:
    world = _world()
    world.acceptor.outcomes = [
        InboxAcceptance("skipped", reason="rate_limited", status=429),
        InboxAcceptance("skipped", reason="native_source_conflict", status=409),
    ]
    _run(world.poller().poll_once)
    lines = {line["message_id"]: line for line in _lines(metrics, "raven_inbox_message")}
    assert (lines["q1"]["outcome"], lines["q1"]["refusal_reason"], lines["q1"]["http_status"]) == (
        "cancelled", "rate_limited", 429)
    assert (lines["q2"]["refusal_reason"], lines["q2"]["http_status"]) == ("native_source_conflict", 409)
    _no_private_text(metrics)


def test_a_message_seen_again_says_so(metrics) -> None:
    world = _world()
    poller = world.poller()
    _run(poller.poll_once)
    metrics.clear()
    _run(poller.rescan, since=world.store.cursor.modified.replace(year=2000))
    reasons = {line["message_id"]: line.get("refusal_reason") for line in _lines(metrics, "raven_inbox_message")}
    assert reasons["q1"] == "seen" and reasons["q2"] == "seen"


def test_an_unavailable_acceptance_is_a_failure_line_with_its_reason(metrics) -> None:
    world = _world()
    world.acceptor.outcomes = [InboxAcceptance("retry", reason="job_queue_full", retry_after_seconds=3)]
    with pytest.raises(InboxUnavailable):
        _run(world.poller().poll_once)
    [line] = [line for line in _lines(metrics, "raven_inbox_message") if line["message_id"] == "q1"]
    assert (line["outcome"], line["error_class"], line["refusal_reason"]) == (
        "failure", "InboxUnavailable", "job_queue_full")
    _no_private_text(metrics)


def test_the_acceptors_http_refusal_becomes_a_code_never_free_text() -> None:
    assert _refusal_code(HTTPException(status_code=409, detail="native_source_conflict")) == "native_source_conflict"
    assert _refusal_code(HTTPException(status_code=422, detail="Student said: ما هو القلب؟")) == "http_422"
    assert _refusal_code(HTTPException(status_code=403, detail={"code": "x"})) == "http_403"


# -- stage_failure ------------------------------------------------------------------


def test_a_failed_poll_is_a_stage_failure_line_not_a_lost_log_text(metrics) -> None:
    world = _world()

    class BrokenPoller:
        async def poll_once(self):
            raise KeyError("ما هو القلب؟")

    service = RavenInboxService(poller=BrokenPoller(), reconciler=None, settings=world.settings)  # type: ignore[arg-type]
    _run(service.run_once)
    [line] = _lines(metrics, "stage_failure")
    assert (line["stage"], line["route_label"], line["error_class"], line["outcome"]) == (
        "admission", "inbox_poll", "KeyError", "failure")
    _no_private_text(metrics)


def test_frappe_down_during_a_poll_is_a_stage_failure_with_its_reason(metrics) -> None:
    world = _world()
    world.fake.failures = [503, 503, 503]
    service = RavenInboxService(poller=world.poller(circuit_failure_threshold=100), reconciler=None,  # type: ignore[arg-type]
                                settings=world.settings)
    _run(service.run_once)
    [line] = _lines(metrics, "stage_failure")
    assert (line["route_label"], line["error_class"], line["refusal_reason"]) == (
        "inbox_poll", "InboxUnavailable", "frappe_unavailable")


def test_a_failed_reconcile_and_cold_start_step_are_stage_failures(metrics) -> None:
    world = _world(reconcile_interval_seconds=1000.0, cold_start_check_seconds=15.0)

    class Reconciler:
        async def reconcile_once(self):
            raise RuntimeError("boom")

        async def announce_model_waits(self):
            raise ValueError("boom")

    service = RavenInboxService(poller=world.poller(), reconciler=Reconciler(), settings=world.settings)  # type: ignore[arg-type]
    _run(service.run_once)
    failures = {(line["route_label"], line["error_class"]) for line in _lines(metrics, "stage_failure")}
    assert failures == {("inbox_reconcile", "RuntimeError"), ("inbox_cold_start", "ValueError")}


# -- frappe_call -------------------------------------------------------------------


def test_every_frappe_call_has_a_line_with_its_method_and_duration(metrics) -> None:
    world = _world()
    _run(world.poller().poll_once)
    calls = _lines(metrics, "frappe_call")
    labels = [line["route_label"] for line in calls]
    assert "get_all_channels" in labels and "get_messages" in labels and "send_message" in labels
    for line in calls:
        assert line["outcome"] == "success" and line["http_status"] == 200 and line["attempts"] == 1
        assert isinstance(line["duration_ms"], int) and line["duration_ms"] >= 0
    _no_private_text(metrics)


def test_a_failed_frappe_call_logs_its_attempts_status_and_error_class(metrics) -> None:
    fake = FakeFrappe()
    fake.failures = [503, 503, 503]
    client = fake.client(circuit_failure_threshold=100)
    with pytest.raises(FrappeUnavailable):
        client.get_message("q1")
    [line] = _lines(metrics, "frappe_call")
    assert line == {**line, "route_label": "get_raven_message", "outcome": "failure", "attempts": 3,
                    "http_status": 503, "error_class": "FrappeUnavailable"}
    assert "q1" not in json.dumps(line), "the document name never reaches the line"


def test_the_circuit_breaker_logs_its_transitions_and_its_fast_refusals(metrics) -> None:
    fake = FakeFrappe()
    fake.failures = [503]
    client = fake.client(circuit_failure_threshold=1, max_retries=0)
    with pytest.raises(FrappeUnavailable):
        client.get_message("q1")
    with pytest.raises(CircuitOpen):
        client.get_message("q1")
    lines = _lines(metrics, "frappe_call")
    assert [line.get("transition") for line in lines if line["route_label"] == "circuit_breaker"] == ["circuit_opened"]
    refused = lines[-1]
    assert (refused["refusal_reason"], refused["attempts"], refused["error_class"]) == (
        "circuit_open", 0, "CircuitOpen")


def test_the_breaker_reports_half_open_and_closed() -> None:
    now = [0.0]
    heard: list[str] = []
    breaker = CircuitBreaker(threshold=1, reset_seconds=5.0, clock=lambda: now[0], on_transition=heard.append)
    breaker.before_call()
    breaker.record_failure()
    now[0] = 10.0
    breaker.before_call()
    breaker.record_success()
    breaker.record_success()  # already closed: nothing new
    assert heard == ["circuit_opened", "circuit_half_open", "circuit_closed"]


def test_a_route_label_is_the_method_never_a_document_or_file_name() -> None:
    assert _route_label("POST", "/api/method/raven.api.chat_stream.get_messages") == "get_messages"
    assert _route_label("GET", "/api/resource/Raven%20Message/q1") == "get_raven_message"
    assert _route_label("PUT", "/api/resource/Raven%20Message/q1") == "update_raven_message"
    assert _route_label("GET", "/api/resource/LMS%20Enrollment") == "list_lms_enrollment"
    assert _route_label("GET", "/private/files/student-notes.pdf") == "download_file"
    assert _route_label("GET", "/somewhere/else") == "unknown_route"


# -- the process name ---------------------------------------------------------------


def test_the_inbox_process_names_itself_raven_inbox(monkeypatch) -> None:
    from contextlib import asynccontextmanager

    import scr.raven_inbox as entry
    from scr.integrations.frappe_rest.composition import RavenIntegration
    from scr.integrations.frappe_rest.settings import RavenInboxSettings

    named: list[str] = []

    @asynccontextmanager
    async def lifespan(_app):
        yield

    app = SimpleNamespace(router=SimpleNamespace(lifespan_context=lifespan), state=SimpleNamespace())
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client(),
                                   inbox_settings=RavenInboxSettings(enabled=False))
    monkeypatch.setattr(entry, "create_app", lambda: app)
    monkeypatch.setattr(entry, "raven_integration_for", lambda _app: integration)
    monkeypatch.setattr(entry, "configure_observability_identity",
                        lambda *, service_name, environment: named.append(service_name))
    anyio.run(entry.run_raven_inbox_from_environment)
    assert named == ["raven-inbox"]
