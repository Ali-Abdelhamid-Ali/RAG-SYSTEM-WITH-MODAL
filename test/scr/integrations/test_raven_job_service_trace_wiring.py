"""P11: the dispatcher hands each delivered job to the trace sink exactly once.

A separate file from ``test_raven_job_service.py`` on purpose: these tests
replace the dispatcher's repository and worker calls with recorders, the same
fakes the delivery tests there use, without touching that file.
"""

from __future__ import annotations

from test.scr.integrations.test_raven_job_service import _admitted_barrier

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
        id=uuid4(), owner_identity_epoch="a" * 64, chat_id=None, kind="answer", question="Explain anemia causes.", question_digest="a" * 64,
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
        retirement_worker_barrier=_admitted_barrier(),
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
        if method == "load_native_answer_lms_provenance_for_delivery":
            return ()
        if method == "load_native_answer_for_delivery":
            return "durably persisted response"
        if method == "record_native_delivery_receipt_and_enqueue_followups":
            if explode_receipt:
                raise RuntimeError("receipt bookkeeping failed")
            return None
        raise AssertionError(method)

    dispatcher._repo_call = repo_call
    dispatcher._native_worker_call = native_call
    dispatcher._schedule_job_preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
    # The receipt-time ``model_runs`` bind left with that table (M8.2).
    assert not hasattr(jobs, "_reconcile_native_raven_answer_bind")
    asyncio.run(dispatcher._run_claimed_delivery(job))
    return job, dispatcher, previews


def _scrub_langsmith_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer shell may export LangSmith variables of its own; pin them."""

    for name in (
        "LANGSMITH_ENDPOINT", "LANGSMITH_API_KEY", "LANGSMITH_PROJECT", "LANGSMITH_TRACING", "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2", "RAG_TRACE_CLOUD_FULL_TEXT",
    ):
        monkeypatch.delenv(name, raising=False)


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
        lambda job, expected: RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id="other-native-row"),
    ],
    ids=["retry", "wrong_receipt"],
)
def test_a_delivery_that_will_be_retried_is_not_submitted(monkeypatch: pytest.MonkeyPatch, outcome_for) -> None:
    """Only a terminal outcome is traced; a requeued delivery is not yet one.
    (A stale source is terminal: see the M8.2 transition tests below.)"""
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
        retirement_worker_barrier=_admitted_barrier(),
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
    _scrub_langsmith_environment(monkeypatch)
    monkeypatch.delenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", raising=False)
    monkeypatch.setattr(observability, "configure_observability_identity", lambda **_kwargs: None)
    monkeypatch.setattr(observability, "configure_safe_namespace_logging", lambda *_names, **_kwargs: None)

    def no_database(*_args, **_kwargs):
        raise AssertionError("the database was configured before the tracing refusal")

    monkeypatch.setattr(db_config.DatabaseSettings, "from_environment", classmethod(no_database))
    # Called without the composition root's ports: refused before the database.
    with pytest.raises(TraceConfigurationRefused, match="no trace exporter backend"):
        asyncio.run(jobs.run_native_dispatcher_from_environment())
    with pytest.raises(TraceConfigurationRefused, match="no job-trace loader"):
        asyncio.run(jobs.run_native_dispatcher_from_environment(trace_exporter_factory=lambda _settings: object()))


def test_the_worker_entry_point_refuses_full_mode_with_a_cloud_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.observability as observability

    monkeypatch.delenv("RAG_TRACE_EXPORT_ENABLED", raising=False)
    monkeypatch.setenv("RAG_TRACE_REDACTION_MODE", "full")
    monkeypatch.setenv("RAG_TRACE_ENDPOINT", "https://api.smith.langchain.com")
    _scrub_langsmith_environment(monkeypatch)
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


# ---------------------------------------------------------------------------
# M8.1: the composition root's ports and the in-process search query
# ---------------------------------------------------------------------------


def test_the_worker_entry_point_builds_the_exporter_before_opening_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An enabled trace configuration is validated, exporter included, before any resource."""

    import scr.DB.config as db_config
    import scr.observability as observability
    from scr.trace_langsmith import langsmith_trace_exporter_factory

    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    _scrub_langsmith_environment(monkeypatch)
    monkeypatch.setenv("RAG_TRACE_EXPORT_ENABLED", "true")
    monkeypatch.setenv("RAG_TRACE_PSEUDONYM_KEY_FILE", str(key))
    monkeypatch.setenv("RAG_TRACE_REDACTION_MODE", "full")
    monkeypatch.delenv("RAG_TRACE_ENDPOINT", raising=False)
    monkeypatch.setattr(observability, "configure_observability_identity", lambda **_kwargs: None)
    monkeypatch.setattr(observability, "configure_safe_namespace_logging", lambda *_names, **_kwargs: None)

    def no_database(*_args, **_kwargs):
        raise AssertionError("the database was configured before the tracing refusal")

    monkeypatch.setattr(db_config.DatabaseSettings, "from_environment", classmethod(no_database))
    loader_calls: list[object] = []
    # Cloud + full without the owner's literal: the boundary refuses first.
    with pytest.raises(TraceConfigurationRefused, match="full"):
        asyncio.run(jobs.run_native_dispatcher_from_environment(
            trace_loader_factory=lambda *args, **kwargs: loader_calls.append(args),
            trace_exporter_factory=langsmith_trace_exporter_factory,
        ))
    # With the literal, the exporter is built next -- and a missing key refuses, still before the database.
    monkeypatch.setenv("RAG_TRACE_CLOUD_FULL_TEXT", "student-text-to-langsmith-approved")
    with pytest.raises(TraceConfigurationRefused, match="LANGSMITH_API_KEY"):
        asyncio.run(jobs.run_native_dispatcher_from_environment(
            trace_loader_factory=lambda *args, **kwargs: loader_calls.append(args),
            trace_exporter_factory=langsmith_trace_exporter_factory,
        ))
    # LangChain's ambient tracing would go around the boundary: refused too.
    monkeypatch.setenv("LANGSMITH_API_KEY", "sentinel" * 4)
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    with pytest.raises(TraceConfigurationRefused, match="LANGCHAIN_TRACING_V2"):
        asyncio.run(jobs.run_native_dispatcher_from_environment(
            trace_loader_factory=lambda *args, **kwargs: loader_calls.append(args),
            trace_exporter_factory=langsmith_trace_exporter_factory,
        ))
    assert loader_calls == []


def test_the_handler_hands_the_search_query_to_the_sink() -> None:
    class QuerySink(RecordingSink):
        def __init__(self) -> None:
            super().__init__()
            self.queries: list[tuple[object, object, object]] = []

        def record_retrieval_query(self, job_id, *, search_query, query_rewrite_status) -> None:
            self.queries.append((job_id, search_query, query_rewrite_status))

    sink = QuerySink()
    dispatcher = jobs.create_native_raven_dispatcher(
        retirement_worker_barrier=_admitted_barrier(),
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object(), _leases=None, _memory=None, _settings=SimpleNamespace()),
        delivery_client=_Delivery(None),
        settings=RavenJobRuntimeSettings(),
        history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(),
        trace_sink=sink,
    )
    handler = dispatcher._native_generation_handler
    job = _job()
    handler._record_trace_retrieval_query(job, SimpleNamespace(query="rewritten anemia causes", query_rewrite_status="rewrite_used"))
    assert sink.queries == [(job.id, "rewritten anemia causes", "rewrite_used")]


def test_a_failing_query_recorder_never_disturbs_generation() -> None:
    class Exploding(RecordingSink):
        def record_retrieval_query(self, *_args, **_kwargs) -> None:
            raise RuntimeError("sink failure must not reach generation")

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=SimpleNamespace(), history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(), trace_sink=Exploding(),
    )
    handler._record_trace_retrieval_query(_job(), SimpleNamespace(query="q", query_rewrite_status="deterministic_baseline"))
    # A sink without the method (the P11 protocol) is accepted silently.
    plain = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=SimpleNamespace(), history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(), trace_sink=RecordingSink(),
    )
    plain._record_trace_retrieval_query(_job(), SimpleNamespace(query="q", query_rewrite_status="deterministic_baseline"))
    assert jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=SimpleNamespace(), history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(),
    )._trace_sink is NULL_JOB_TRACE_SINK


def test_the_query_is_recorded_right_after_retrieval_in_the_generation_path() -> None:
    """Static check: the hand-off sits on the library path, after ``prepare``."""

    import inspect

    source = inspect.getsource(jobs.NativeRavenJobGenerationHandler._generate_answer)
    prepare = source.index("self._library_context_assembler.prepare")
    record = source.index("self._record_trace_retrieval_query(job, library_context)")
    assert prepare < record


# ---------------------------------------------------------------------------
# M8.2 review: every terminal job reaches the trace, not only a delivered answer
# ---------------------------------------------------------------------------

from scr.DB.crud.jobs import PreDispatchRescheduleResult  # noqa: E402
from scr.trace_export import BoundedJobTraceSink, JobTraceRecord, ModelRunFact  # noqa: E402


@pytest.mark.parametrize(
    ("method", "result", "submitted"),
    [
        ("mark_ambiguous_failure", None, True),
        ("fail_generation_terminal", None, True),
        ("fail_pre_dispatch", None, True),
        ("fail_delivery_terminal", None, True),
        ("complete_native_summary_if_fenced", True, True),
        ("reschedule_pre_dispatch", PreDispatchRescheduleResult.EXHAUSTED, True),
        ("reschedule_pre_dispatch", PreDispatchRescheduleResult.REQUEUED, False),
        ("reschedule_known_rejection", PreDispatchRescheduleResult.EXHAUSTED, True),
        ("reschedule_known_rejection", PreDispatchRescheduleResult.REQUEUED, False),
        ("fail_pre_dispatch_if_budget_exhausted", True, True),
        ("fail_pre_dispatch_if_budget_exhausted", False, False),
        ("fail_native_library_pre_dispatch_if_deadline_exhausted", True, True),
        ("fail_native_library_pre_dispatch_if_deadline_exhausted", False, False),
        # Not terminal for the trace: no model call, a retry, or still running.
        ("skip_native_summary_if_fenced", True, False),
        ("reschedule_delivery", None, False),
        ("mark_generation_started", None, False),
        ("persist_native_answer_if_fenced", object(), False),
    ],
)
def test_a_terminal_transition_hands_the_job_to_the_trace_sink(method, result, submitted) -> None:
    sink = RecordingSink()
    job_id = uuid4()
    jobs._submit_trace_after_transition(sink, method, {"job_id": job_id, "lease_fence": 3}, result)
    assert sink.submitted == ([job_id] if submitted else [])


def test_the_transition_hand_off_never_raises() -> None:
    jobs._submit_trace_after_transition(RecordingSink(explode=True), "fail_pre_dispatch", {"job_id": uuid4()}, None)
    jobs._submit_trace_after_transition(None, "fail_pre_dispatch", {"job_id": uuid4()}, None)
    jobs._submit_trace_after_transition(RecordingSink(), "fail_pre_dispatch", {}, None)


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def begin(self):
        return self


class _Repository:
    def __init__(self, results: dict[str, object]) -> None:
        self.results = results

    def __getattr__(self, method: str):
        return lambda **_kwargs: self.results.get(method)


def _dispatcher_with_real_repo_call(sink, results: dict[str, object]) -> RavenJobDispatcher:
    return RavenJobDispatcher(
        retirement_worker_barrier=_admitted_barrier(),
        session_factory=_Session,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=_Delivery(None),
        settings=RavenJobRuntimeSettings(delivery_retry_delay_seconds=9),
        repository_factory=lambda _session: _Repository(results),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
        trace_sink=sink,
    )


def test_a_stale_delivery_is_terminal_and_is_submitted_once_through_the_real_repo_call() -> None:
    """The generated (paid) answer of a job whose source went stale is traced."""

    sink = RecordingSink()
    dispatcher = _dispatcher_with_real_repo_call(sink, {})
    job = _job()

    async def native_call(method: str, **_kwargs):
        if method == "load_native_answer_lms_provenance_for_delivery":
            return ()
        if method == "load_native_answer_for_delivery":
            return "durably persisted response"
        raise AssertionError(method)

    dispatcher._native_worker_call = native_call
    dispatcher._schedule_job_preview = lambda *_args, **_kwargs: None
    dispatcher._delivery = _Delivery(RavenDeliveryStaleSource("source revision advanced"))
    asyncio.run(dispatcher._run_claimed_delivery(job))
    assert sink.submitted == [job.id]


def test_an_exhausted_pre_dispatch_budget_is_submitted_and_a_requeue_is_not() -> None:
    sink = RecordingSink()
    job = _job()
    dispatcher = _dispatcher_with_real_repo_call(
        sink, {"reschedule_pre_dispatch": PreDispatchRescheduleResult.REQUEUED},
    )
    dispatcher._schedule_job_preview = lambda *_args, **_kwargs: None
    assert asyncio.run(dispatcher._reschedule_pre_dispatch(job, delay_seconds=1, failure_kind="channel_busy")) is False
    assert sink.submitted == []
    dispatcher = _dispatcher_with_real_repo_call(
        sink, {"reschedule_pre_dispatch": PreDispatchRescheduleResult.EXHAUSTED},
    )
    dispatcher._schedule_job_preview = lambda *_args, **_kwargs: None
    assert asyncio.run(dispatcher._reschedule_pre_dispatch(job, delay_seconds=1, failure_kind="channel_busy")) is True
    assert sink.submitted == [job.id]


def _fact(kind: str, outcome: str, *, failure_kind: str | None = None, http_status: int | None = None) -> ModelRunFact:
    from datetime import UTC, datetime

    now = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    return ModelRunFact(
        run_id=uuid4(), invocation_kind=kind, outcome=outcome, provider="gateway", configured_model="medmo",
        returned_model=None, prompt_version=None, started_at=now, completed_at=now, latency_ms=5,
        input_tokens=None, output_tokens=None, total_tokens=None, cached_tokens=None, finish_reason=None,
        failure_kind=failure_kind, upstream_http_status=http_status, usage_source=None,
    )


@pytest.mark.parametrize(
    ("job_kind", "job_state", "run_kind", "run_outcome"),
    [
        ("answer", "failed", "answer", "failed"),
        ("answer", "uncertain", "answer", "uncertain"),
        ("summary", "delivered", "summary", "succeeded"),
    ],
)
def test_summary_and_failed_runs_reach_the_exported_trace(job_kind, job_state, run_kind, run_outcome) -> None:
    """In process, end to end: fact -> sink -> loader record -> built trace."""

    from scr.trace_export import build_job_trace

    job_id = uuid4()

    class _Loader:
        def load_job_trace(self, requested):
            assert requested == job_id
            return JobTraceRecord(
                job_id=job_id, kind=job_kind, state=job_state, owner_user_id="o", site="s", channel_id="c",
                question_message_id="q", failure_kind="native_source_stale" if job_state == "failed" else None,
            )

    built: list[object] = []

    class _Redactor:
        def redact_trace(self, raw):
            built.append(raw)
            return None  # stop before the exporter; the raw tree is what we assert

    sink = BoundedJobTraceSink(
        loader=_Loader(), exporter=object(), redactor=_Redactor(),  # type: ignore[arg-type]
        capacity=4, max_age_seconds=60,
    )
    fact = _fact(run_kind, run_outcome, failure_kind="transport" if run_outcome != "succeeded" else None,
                 http_status=502 if run_outcome == "failed" else None)
    # The summary's key is now the job id itself, not ``<job>:chunk:<n>``.
    sink.record_model_run(str(job_id), fact)
    jobs._submit_trace_after_transition(
        sink, "mark_ambiguous_failure" if job_state == "uncertain" else "fail_pre_dispatch"
        if job_state == "failed" else f"complete_native_{job_kind}_if_fenced", {"job_id": job_id}, None,
    )
    asyncio.run(sink.drain_once())
    assert len(built) == 1
    spans = {span.name: span for span in built[0].spans}
    assert spans["job"].attributes["job_state"] == job_state
    run = spans["model_run"].attributes
    assert (run["invocation_kind"], run["run_outcome"]) == (run_kind, run_outcome)
    if run_outcome == "failed":
        assert (run["run_failure_kind"], run["upstream_http_status"]) == ("transport", 502)
    assert sink.facts.take(job_id) is None, "the facts were taken by the export, not left to evict"
    assert build_job_trace  # imported for the reader: this is the tree it builds


def test_a_summary_chunk_run_is_keyed_by_the_job_id() -> None:
    """A ``<job>:chunk:<n>`` key is not a UUID; the fact buffer dropped it silently."""

    import inspect

    source = inspect.getsource(jobs.NativeRavenJobGenerationHandler._generate_auxiliary)
    assert 'logical_request_id=f"' not in source
    assert "logical_request_id=str(job.id)" in source


# ---------------------------------------------------------------------------
# Tracing coverage (2026-11-01): cold-start waits, candidates, request entry
# ---------------------------------------------------------------------------


class _FactSink(RecordingSink):
    def __init__(self) -> None:
        super().__init__()
        self.requeues: list[tuple[object, object, object]] = []
        self.candidates: list[tuple[object, object]] = []
        self.entries: list[tuple[object, object]] = []

    def record_requeue(self, job_id, *, failure_kind, delay_seconds) -> None:
        self.requeues.append((job_id, failure_kind, delay_seconds))

    def record_retrieval_candidates(self, job_id, facts) -> None:
        self.candidates.append((job_id, facts))

    def record_request_entry(self, job_id, *, message_created_at) -> None:
        self.entries.append((job_id, message_created_at))


def test_every_requeue_and_its_delay_reach_the_sink_and_a_terminal_one_does_not() -> None:
    sink = _FactSink()
    job_id = uuid4()
    kwargs = {"job_id": job_id, "lease_fence": 3, "failure_kind": jobs.COLD_MODEL_FAILURE_KIND, "delay_seconds": 15.0}
    jobs._submit_trace_after_transition(sink, "reschedule_pre_dispatch", kwargs, PreDispatchRescheduleResult.REQUEUED)
    jobs._submit_trace_after_transition(sink, "reschedule_pre_dispatch", kwargs, PreDispatchRescheduleResult.EXHAUSTED)
    jobs._submit_trace_after_transition(sink, "reschedule_delivery", kwargs, None)
    assert sink.requeues == [(job_id, "model_cold_start", 15.0)]
    assert sink.submitted == [job_id]


def test_a_three_minute_cold_start_is_visible_on_the_exported_answer_trace() -> None:
    """Dispatcher -> real repo call -> bounded sink -> redaction: one wait span, two reschedules."""

    from datetime import UTC, datetime, timedelta

    from scr.trace_redaction import IDENTIFIERS_ONLY, TraceRedactor

    class Exporter:
        def __init__(self) -> None:
            self.traces = []

        async def export(self, trace) -> None:
            self.traces.append(trace)

    job = _job()
    accepted = datetime.now(UTC) - timedelta(minutes=3)
    job.first_pre_dispatch_at = accepted + timedelta(seconds=1)
    loader_record = JobTraceRecord(
        job_id=job.id, kind="answer", state="delivered", owner_user_id=job.owner_user_id, site=job.site,
        channel_id=job.channel_id, question_message_id=job.question_message_id, accepted_at=accepted,
        first_pre_dispatch_at=job.first_pre_dispatch_at, generation_started_at=datetime.now(UTC) + timedelta(seconds=1),
        completed_at=datetime.now(UTC) + timedelta(seconds=5), attempts=3, request_channel="raven",
    )
    sink = BoundedJobTraceSink(
        loader=SimpleNamespace(load_job_trace=lambda _job_id: loader_record), exporter=Exporter(),
        redactor=TraceRedactor(mode=IDENTIFIERS_ONLY, pseudonym_key=b"k" * 32), capacity=4, max_age_seconds=60,
    )
    job.accepted_at = accepted
    dispatcher = _dispatcher_with_real_repo_call(sink, {"reschedule_pre_dispatch": PreDispatchRescheduleResult.REQUEUED})
    dispatcher._model_readiness = SimpleNamespace()  # the wait is enabled only with a readiness probe
    dispatcher._schedule_job_preview = lambda *_args, **_kwargs: None
    assert asyncio.run(dispatcher.wait_for_model(job, failure_kind=jobs.COLD_MODEL_FAILURE_KIND)) is True
    assert asyncio.run(dispatcher._reschedule_pre_dispatch(job, delay_seconds=1, failure_kind="channel_busy")) is False
    assert asyncio.run(dispatcher.wait_for_model(job, failure_kind=jobs.CAPACITY_MODEL_FAILURE_KIND)) is True
    assert sink.submit_job_completed(job.id) is True
    assert asyncio.run(sink.drain_once()) == 1
    (trace,) = sink._exporter.traces
    # One wait span for the whole model wait, counting each kind apart.
    (wait,) = [span for span in trace.spans if span.name == "model_cold_start_wait"]
    assert wait.attributes["cold_start_reschedules"] == 1
    assert wait.attributes["capacity_reschedules"] == 1
    assert wait.attributes["cold_start_wait_ms"] >= 0
    assert trace.root.attributes["reschedule_count"] == 2
    assert trace.root.attributes["pre_generation_wait_ms"] >= 180_000


def test_the_handler_hands_the_retrieval_candidates_and_message_time_to_the_sink() -> None:
    from datetime import UTC, datetime

    from scr.trace_export import RetrievalTraceFacts

    sink = _FactSink()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=SimpleNamespace(), history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(), trace_sink=sink,
    )
    job = _job()
    facts = RetrievalTraceFacts(search_candidate_count=3)
    handler._record_trace_retrieval_query(job, SimpleNamespace(
        query="q", query_rewrite_status="deterministic_baseline", decision=SimpleNamespace(trace_facts=facts),
    ))
    created = datetime(2026, 11, 1, 8, 59, 58, tzinfo=UTC)
    handler._record_trace_request_entry(job, SimpleNamespace(message_created_at=created))
    assert sink.candidates == [(job.id, facts)] and sink.entries == [(job.id, created)]
    # No decision (a no-library answer) records no candidates.
    handler._record_trace_retrieval_query(job, SimpleNamespace(query="q", query_rewrite_status="x"))
    assert len(sink.candidates) == 1


def test_failing_candidate_and_entry_recorders_never_disturb_generation() -> None:
    class Exploding(RecordingSink):
        def record_retrieval_candidates(self, *_args, **_kwargs) -> None:
            raise RuntimeError("sink failure must not reach generation")

        def record_request_entry(self, *_args, **_kwargs) -> None:
            raise RuntimeError("sink failure must not reach generation")

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=SimpleNamespace(), history_provider=object(),
        native_store_factory=lambda: SimpleNamespace(), trace_sink=Exploding(),
    )
    handler._record_trace_retrieval_query(_job(), SimpleNamespace(decision=SimpleNamespace(trace_facts=object())))
    handler._record_trace_request_entry(_job(), SimpleNamespace(message_created_at=None))


def test_the_message_time_is_recorded_right_after_the_source_is_proven() -> None:
    import inspect

    source = inspect.getsource(jobs.NativeRavenJobGenerationHandler._generate_answer)
    proven = source.index("source = self._validate_native_history(")
    recorded = source.index("self._record_trace_request_entry(job, source)")
    assistant_turn = source.index("assistant_turn = await self._assistant_turn(")
    assert proven < recorded < assistant_turn
