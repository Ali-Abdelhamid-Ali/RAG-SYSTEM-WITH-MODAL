"""P11: the dispatcher hands each delivered job to the trace sink exactly once.

A separate file from ``test_raven_job_service.py`` on purpose: these tests
replace the dispatcher's repository and worker calls with recorders, the same
fakes the delivery tests there use, without touching that file.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import scr.integrations.raven_job_service as jobs
from scr.integrations.raven_job_contract import (
    RavenDeliveryError,
    RavenDeliveryReceipt,
    RavenDeliveryStaleSource,
)
from scr.integrations.raven_job_service import RavenJobDispatcher, RavenJobRuntimeSettings
from scr.trace_export import NULL_JOB_TRACE_SINK
from scr.trace_redaction import TraceConfigurationRefused


class RecordingSink:
    def __init__(self, *, explode: bool = False) -> None:
        self.submitted: list[UUID] = []
        self.explode = explode

    def submit_job_completed(self, job_id: UUID | str) -> bool:
        if self.explode:
            raise RuntimeError("sink failure must not reach delivery")
        self.submitted.append(job_id)  # type: ignore[arg-type]
        return True


def _job() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question="Explain anemia causes.", question_digest="a" * 64,
        question_message_id="source-a", owner_user_id="student-a", site="raven.localhost", channel_id="thread-a",
        source_revision=1, lease_fence=4, reply_message_id=None,
    )


class _Delivery:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome

    async def deliver(self, payload: object) -> object:
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _deliver(monkeypatch: pytest.MonkeyPatch, outcome_for, *, sink=None, explode_receipt: bool = False):
    job = _job()
    expected = str(jobs.deterministic_reply_id(job.site, job.channel_id, job.question_message_id, job.source_revision))
    outcome = outcome_for(job, expected)
    kwargs = {} if sink is None else {"trace_sink": sink}
    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=_Delivery(outcome),
        settings=RavenJobRuntimeSettings(delivery_retry_delay_seconds=9),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
        **kwargs,
    )
    previews: list[tuple[str, str | None]] = []

    async def repo_call(method: str, **_kwargs):
        return None

    async def native_call(method: str, **_kwargs):
        if method == "load_native_answer_for_delivery":
            return "durably persisted response"
        if method == "record_native_delivery_receipt_and_enqueue_followups":
            if explode_receipt:
                raise RuntimeError("receipt bookkeeping failed")
            return None
        raise AssertionError(method)

    async def reconcile(*_args, **_kwargs):
        return 0

    dispatcher._repo_call = repo_call
    dispatcher._native_worker_call = native_call
    dispatcher._schedule_job_preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
    monkeypatch.setattr(jobs, "_reconcile_native_raven_answer_bind", reconcile)
    asyncio.run(dispatcher._run_claimed_delivery(job))
    return job, dispatcher, previews


def test_a_delivered_job_is_submitted_to_the_trace_sink_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = RecordingSink()
    job, _dispatcher, previews = _deliver(
        monkeypatch, lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected), sink=sink
    )
    assert previews == [("committed", "delivered")]
    assert sink.submitted == [job.id]


@pytest.mark.parametrize(
    "outcome_for",
    [
        lambda job, expected: RavenDeliveryError("callback timeout"),
        lambda job, expected: RavenDeliveryStaleSource("source revision advanced"),
        lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id="other-native-row"),
    ],
    ids=["retry", "stale", "wrong_receipt"],
)
def test_an_undelivered_job_is_not_submitted(monkeypatch: pytest.MonkeyPatch, outcome_for) -> None:
    sink = RecordingSink()
    _deliver(monkeypatch, outcome_for, sink=sink)
    assert sink.submitted == []


def test_a_failed_receipt_transaction_submits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sink = RecordingSink()
    _deliver(
        monkeypatch,
        lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected),
        sink=sink,
        explode_receipt=True,
    )
    assert sink.submitted == []


def test_a_sink_failure_never_disturbs_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_row, _dispatcher, previews = _deliver(
        monkeypatch,
        lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected),
        sink=RecordingSink(explode=True),
    )
    assert previews == [("committed", "delivered")]


def test_the_dispatcher_defaults_to_the_null_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_row, dispatcher, previews = _deliver(
        monkeypatch, lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected)
    )
    assert dispatcher._trace_sink is NULL_JOB_TRACE_SINK
    assert previews == [("committed", "delivered")]


def test_create_native_raven_dispatcher_passes_the_sink_through() -> None:
    sink = RecordingSink()
    dispatcher = jobs.create_native_raven_dispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object(), _leases=None, _memory=None, _settings=SimpleNamespace()),
        delivery_client=_Delivery(None),
        settings=RavenJobRuntimeSettings(),
        history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(),
        trace_sink=sink,
    )
    assert dispatcher._trace_sink is sink


def test_the_worker_entry_point_refuses_enabled_tracing_before_opening_anything(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import scr.DB.config as db_config
    import scr.observability as observability

    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    monkeypatch.setenv("RAG_TRACE_EXPORT_ENABLED", "true")
    monkeypatch.setenv("RAG_TRACE_ENDPOINT", "http://localhost:1984")
    monkeypatch.setenv("RAG_TRACE_PSEUDONYM_KEY_FILE", str(key))
    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    monkeypatch.setattr(observability, "configure_observability_identity", lambda **_kwargs: None)
    monkeypatch.setattr(observability, "configure_safe_namespace_logging", lambda *_names, **_kwargs: None)

    def no_database(*_args, **_kwargs):
        raise AssertionError("the database was configured before the tracing refusal")

    monkeypatch.setattr(db_config.DatabaseSettings, "from_environment", classmethod(no_database))
    with pytest.raises(TraceConfigurationRefused, match="pending decisions"):
        asyncio.run(jobs.run_native_dispatcher_from_environment())


def test_the_worker_entry_point_refuses_full_mode_with_a_cloud_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.observability as observability

    monkeypatch.delenv("RAG_TRACE_EXPORT_ENABLED", raising=False)
    monkeypatch.setenv("RAG_TRACE_REDACTION_MODE", "full")
    monkeypatch.setenv("RAG_TRACE_ENDPOINT", "https://api.smith.langchain.com")
    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    monkeypatch.setattr(observability, "configure_observability_identity", lambda **_kwargs: None)
    monkeypatch.setattr(observability, "configure_safe_namespace_logging", lambda *_names, **_kwargs: None)
    with pytest.raises(TraceConfigurationRefused, match="full"):
        asyncio.run(jobs.run_native_dispatcher_from_environment())


def test_removing_the_completion_hand_off_makes_the_wiring_test_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check: neutralise the hand-off, the exactly-once test must fail."""

    monkeypatch.setattr(RavenJobDispatcher, "_submit_job_trace", lambda self, job: None)
    with pytest.raises(AssertionError):
        test_a_delivered_job_is_submitted_to_the_trace_sink_exactly_once(monkeypatch)
