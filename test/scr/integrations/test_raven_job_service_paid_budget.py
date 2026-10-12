"""How the durable Raven dispatcher must classify a refused paid answer.

``scr/model_cost_ledger.py`` already proves that a configured but exhausted,
expired or missing spend envelope refuses *before* a request is built or sent.
Since M4.12 (2026-10-12) an *unconfigured* ledger no longer refuses -- the call
proceeds unmetered -- so every test here configures an expired envelope, the
realistic way a configured ledger cannot be honoured.  This file
proves the consequence the job service owes a student: that refusal is a
transient operational condition, so the fenced job is **rescheduled** onto the
normal retry path rather than recorded as an uncertain, never-regenerated
failure.  Quarantining it would permanently strand a question that cost nothing.

The dangerous half of that change is guarded here too: a genuinely ambiguous
failure — one whose request may have reached the provider — must still
quarantine, because rescheduling it risks a second paid generation.

Every test is offline by construction.  An autouse fixture turns any outbound
HTTP, and even *building* a request, into a failure.  These tests live in their
own file on purpose: the module mirror next door drives clients through
``httpx.MockTransport``, which a blanket ``send`` fixture would break.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

import scr.integrations.raven_job_service as jobs
from scr.DB.crud.jobs import PreDispatchRescheduleResult
from scr.model_cost_ledger import LEDGER_PATH_ENV, PaidCallRefused, paid_call_guard
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator
from test.scr.test_model_cost_ledger import approved_test_envelope


# Student-identifying text planted into every call below.  It must never reach
# a durable failure_kind, a log line or a metric label.
STUDENT_QUESTION = "Fatima Al-Masri asked about retinal detachment"
STUDENT_USER_ID = "student-7781@university.invalid"
PLANTED = (STUDENT_QUESTION, STUDENT_USER_ID, "Fatima", "Al-Masri")


@pytest.fixture(autouse=True)
def _no_outbound_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No paid request may be sent — or even built — in this file."""
    for client in (httpx.Client, httpx.AsyncClient):
        monkeypatch.setattr(
            client, "send", lambda *args, **kwargs: pytest.fail("HTTP must not run")
        )
        monkeypatch.setattr(
            client,
            "build_request",
            lambda *args, **kwargs: pytest.fail("a refused paid call must not build a request"),
        )


@pytest.fixture(autouse=True)
def _expired_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """A configured ledger whose approved window has closed (M4.12).

    Kept outside the test's own ``tmp_path`` so a test can still prove that a
    refusal writes nothing into a directory it inspects.
    """
    now = datetime.now(UTC)
    envelope = approved_test_envelope(
        tmp_path_factory.mktemp("expired-ledger"),
        starts_at=(now - timedelta(hours=2)).isoformat(),
        expires_at=(now - timedelta(minutes=1)).isoformat(),
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))


# ---------------------------------------------------------------------------
# Shared synthetic worker surface
# ---------------------------------------------------------------------------


def _source():
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, tzinfo=UTC)
    return VerifiedRavenSource(
        owner_user_id=STUDENT_USER_ID, assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="source-a", content=STUDENT_QUESTION, message_created_at=now,
        role="user", source_key="a" * 64, source_revision=1,
    )


class _Lease:
    async def assert_held(self):
        return None

    async def release(self):
        return None


class _Leases:
    async def acquire(self, **_kwargs):
        return _Lease()


class _GuardedModelClient:
    """A model client that reaches the *real* cost guard before dispatching.

    Nothing in here raises ``PaidCallRefused`` itself: the guard decides, which
    is the whole point.  ``dispatched`` stays empty whenever it refuses, and
    building the request would trip the autouse HTTP fixture as well.
    """

    def __init__(self) -> None:
        self.dispatched: list[object] = []
        self.guard_entries: list[object] = []

    async def _guarded(self):
        with paid_call_guard("answer") as reservation:
            self.guard_entries.append(reservation)
            self.dispatched.append(
                httpx.Client().build_request("POST", "https://gateway.invalid/v1/chat/completions")
            )
            raise AssertionError("a refused paid call must never dispatch")

    async def generate_with_telemetry(self, **_kwargs):
        return await self._guarded()


class _AmbiguousModelClient:
    """A client whose failure may have reached the provider.

    This is deliberately a bare ``RuntimeError``.  ``PaidCallRefused`` is also a
    ``RuntimeError``, so a handler that caught the base class would wrongly make
    this reschedulable and risk a second paid generation.
    """

    async def generate_with_telemetry(self, **_kwargs):
        raise RuntimeError("synthetic ambiguous provider outcome")


def _native_handler(model_client) -> tuple[object, list, list]:
    source = _source()

    class History:
        def history_through_source(self, **_kwargs):
            return (source,)

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=_Leases(),
            _memory=SQLChatMemoryOrchestrator(token_budget=6_000),
            _llm=model_client,
            _settings=SimpleNamespace(
                history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"
            ),
        ),
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, facts=()
    )
    calls: list[tuple[str, dict[str, object]]] = []
    previews: list[tuple[str, str | None]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        if method == "reschedule_known_rejection":
            return PreDispatchRescheduleResult.REQUEUED
        return None

    async def native_call(method: str, **_kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    handler._preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append(
        (event_type, state)
    )
    return handler, calls, previews


def _native_job():
    source = _source()
    return SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content,
        question_digest=source.question_digest, question_message_id=source.message_id,
        owner_user_id=STUDENT_USER_ID, site="raven.localhost", channel_id="thread-a",
        source_revision=1, lease_fence=1,
    )


# ---------------------------------------------------------------------------
# The defect: a transient budget condition must not quarantine a question
# ---------------------------------------------------------------------------


def test_a_refused_paid_answer_is_rescheduled_and_never_quarantined() -> None:
    """Nothing was spent, so the student's question stays retryable."""

    client = _GuardedModelClient()
    handler, calls, previews = _native_handler(client)
    job = _native_job()

    asyncio.run(handler._generate_answer(job))

    # The real guard refused; the body of the reservation never ran.
    assert client.guard_entries == [] and client.dispatched == []
    assert [method for method, _ in calls] == [
        "mark_generation_started",
        "reschedule_known_rejection",
    ]
    assert calls[-1][1] == {
        "job_id": job.id,
        "lease_fence": 1,
        "delay_seconds": 1,
        "failure_kind": "paid_budget_unavailable",
        # A refused reservation issued no provider request, so it must not
        # consume the provider-rejection budget.
        "counts_as_provider_rejection": False,
        "max_provider_rejections": handler._max_provider_rejections,
        "max_pre_dispatch_elapsed_seconds": handler._max_pre_dispatch_elapsed_seconds,
    }
    # Requeued, not uncertain: the job re-enters the same fenced retry path.
    assert previews[-1] == ("snapshot", "pending")
    assert not any(preview == ("uncertain", "uncertain") for preview in previews)


def test_a_refused_paid_answer_writes_no_ledger_state_and_builds_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reschedule is a classification change only; it spends nothing."""

    # Configured, but the envelope does not exist — the same fail-closed shape
    # as the current deliberate state, with a directory we can inspect.
    ledger = tmp_path / "allocation.json"
    monkeypatch.setenv(LEDGER_PATH_ENV, str(ledger))

    client = _GuardedModelClient()
    handler, calls, _previews = _native_handler(client)

    asyncio.run(handler._generate_answer(_native_job()))

    assert [method for method, _ in calls][-1] == "reschedule_known_rejection"
    # No state file, no lock file, no temporary: a refusal commits no budget.
    assert sorted(entry.name for entry in tmp_path.iterdir()) == []
    assert client.guard_entries == [] and client.dispatched == []


def test_the_refusal_is_proven_by_the_real_guard_not_by_the_test() -> None:
    """The same expired-ledger environment really does refuse, pre-dispatch."""

    with pytest.raises(PaidCallRefused) as refusal:
        with paid_call_guard("answer"):
            pytest.fail("the guard must refuse before its body runs")
    assert refusal.value.code == "ledger_expired"


# ---------------------------------------------------------------------------
# The dangerous half: an ambiguous failure must still quarantine
# ---------------------------------------------------------------------------


def test_an_ambiguous_provider_failure_still_quarantines_after_dispatch() -> None:
    """A request that may have reached the provider is never requeued."""

    handler, calls, previews = _native_handler(_AmbiguousModelClient())
    job = _native_job()

    asyncio.run(handler._generate_answer(job))

    assert [method for method, _ in calls] == [
        "mark_generation_started",
        "mark_ambiguous_failure",
    ]
    assert calls[-1][1] == {
        "job_id": job.id,
        "lease_fence": 1,
        "failure_kind": "runtimeerror",
    }
    assert previews[-1] == ("uncertain", "uncertain")
    assert not any(method == "reschedule_known_rejection" for method, _ in calls)


def test_no_durable_failure_record_or_log_line_carries_student_text(caplog) -> None:
    """The refusal is observable; the student behind it is not."""

    caplog.set_level("DEBUG")
    handler, calls, previews = _native_handler(_GuardedModelClient())
    asyncio.run(handler._generate_answer(_native_job()))

    recorded = " ".join(
        f"{method} {sorted(f'{key}={value}' for key, value in kwargs.items())}"
        for method, kwargs in calls
    )
    recorded += " " + " ".join(record.getMessage() for record in caplog.records)
    recorded += " " + " ".join(f"{event}{state}" for event, state in previews)
    for planted in PLANTED:
        assert planted not in recorded
    # The durable kind is a fixed short string, well inside the column bound.
    kind = calls[-1][1]["failure_kind"]
    assert kind == "paid_budget_unavailable" and len(kind) <= 64


# The legacy projection dispatcher's copies of these cases were removed with
# that dispatcher (native persistence is the only mode); the native handler
# cases above and below are the whole surface now.


# ---------------------------------------------------------------------------
# The auxiliary (derived title/summary) paths
#
# A *title* is exactly one paid call with no paid work after it returns, so a
# refusal there is as safely reschedulable as on the answer paths.  A *summary*
# is not: ``summarize_records_with_telemetry`` issues one paid call per
# transcript chunk, so a refusal on a later chunk can follow budget that
# earlier chunks already committed.  It must keep quarantining.
# ---------------------------------------------------------------------------


class _GuardedTitleClient(_GuardedModelClient):
    async def complete_metadata_with_telemetry(self, **_kwargs):
        return await self._guarded()


class _GuardedSummaryClient(_GuardedModelClient):
    async def summarize_with_telemetry(self, **_kwargs):
        return await self._guarded()


class _AmbiguousTitleClient:
    async def complete_metadata_with_telemetry(self, **_kwargs):
        raise RuntimeError("synthetic ambiguous provider outcome")


def _auxiliary_recorders(target) -> tuple[list, list]:
    repo_calls: list[tuple[str, dict[str, object]]] = []
    native_calls: list[str] = []

    async def repo_call(method: str, **kwargs):
        repo_calls.append((method, kwargs))
        if method == "reschedule_known_rejection":
            return PreDispatchRescheduleResult.REQUEUED
        return None

    async def native_call(method: str, **_kwargs):
        native_calls.append(method)
        if method == "load_native_answer_context":
            return SimpleNamespace(
                owner_user_id=STUDENT_USER_ID, site="raven.localhost", channel_id="thread-a",
                question_message_id="source-a", source_revision=1, question=STUDENT_QUESTION,
                raven_reply_message_id="reply-a",
            )
        return None

    target._repo_call = repo_call
    target._native_call = native_call
    return repo_calls, native_calls


def _native_auxiliary_handler(model_client):
    """A native auxiliary handler whose only unstubbed I/O is the paid call."""

    now = datetime(2026, 10, 1, tzinfo=UTC)
    terminal = SimpleNamespace(
        message_id="reply-a", assigned_bot_id="bot-a", message_created_at=now,
        owner_user_id=STUDENT_USER_ID, site="raven.localhost",
        conversation_channel_id="thread-a", role="assistant", content="synthetic answer",
    )
    asked = SimpleNamespace(
        message_id="source-a", role="user", content=STUDENT_QUESTION,
        message_created_at=now, assigned_bot_id="bot-a",
    )

    class History:
        def history_through_source(self, **_kwargs):
            return (asked, terminal)

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=_Leases(),
            _llm=model_client,
            _settings=SimpleNamespace(
                request_timeout_seconds=60, medmo_model="medmo-test", history_limit=20,
                summary_char_budget=4_000, summary_max_tokens=256,
                # Compaction is due, so a summary reaches the paid guard.
                memory_token_budget=1,
            ),
        ),
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    source = _source()

    async def assert_current(**_kwargs):
        return source

    async def history_source(**_kwargs):
        return terminal

    async def superseded(**_kwargs):
        return frozenset()

    handler._assert_current_native_question = assert_current
    handler._history_source = history_source
    handler._superseded_native_reply_message_ids = superseded
    handler._validate_native_history = lambda *_args, **_kwargs: None
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, summary_version=0
    )
    repo_calls, native_calls = _auxiliary_recorders(handler)
    return handler, repo_calls, native_calls


def _native_title_job():
    return SimpleNamespace(
        id=uuid4(), kind="title", question=STUDENT_QUESTION,
        question_digest=_source().question_digest, question_message_id="source-a",
        owner_user_id=STUDENT_USER_ID, site="raven.localhost", channel_id="thread-a",
        source_revision=1, lease_fence=1,
    )


def _native_summary_job():
    job = _native_title_job()
    job.kind = "summary"
    job.summary_coalesce_version = 0
    return job


def test_native_title_refusal_is_rescheduled_not_quarantined() -> None:
    """One paid call, nothing spent: the derived title stays retryable."""

    client = _GuardedTitleClient()
    handler, repo_calls, native_calls = _native_auxiliary_handler(client)
    job = _native_title_job()

    asyncio.run(handler._generate_auxiliary(job))

    assert client.guard_entries == [] and client.dispatched == []
    assert [method for method, _ in repo_calls] == [
        "mark_generation_started",
        "reschedule_known_rejection",
    ]
    assert repo_calls[-1][1]["failure_kind"] == "paid_budget_unavailable"
    assert repo_calls[-1][1]["counts_as_provider_rejection"] is False
    assert "complete_native_title_if_fenced" not in native_calls


def test_native_summary_refusal_still_quarantines_because_it_is_multi_chunk() -> None:
    """A per-chunk paid loop may already have spent, so it is never requeued."""

    client = _GuardedSummaryClient()
    handler, repo_calls, _native_calls = _native_auxiliary_handler(client)
    job = _native_summary_job()

    asyncio.run(handler._generate_auxiliary(job))

    assert client.guard_entries == [] and client.dispatched == []
    assert [method for method, _ in repo_calls] == [
        "mark_generation_started",
        "mark_ambiguous_failure",
    ]
    assert not any(method == "reschedule_known_rejection" for method, _ in repo_calls)
    # Still a fixed short string with no student text in it.
    assert repo_calls[-1][1]["failure_kind"] == "paidcallrefused"


def test_native_title_ambiguous_failure_still_quarantines() -> None:
    """``PaidCallRefused`` is a ``RuntimeError``; the base class must not match."""

    handler, repo_calls, _native_calls = _native_auxiliary_handler(_AmbiguousTitleClient())

    asyncio.run(handler._generate_auxiliary(_native_title_job()))

    assert [method for method, _ in repo_calls] == [
        "mark_generation_started",
        "mark_ambiguous_failure",
    ]
    assert repo_calls[-1][1]["failure_kind"] == "runtimeerror"


def test_auxiliary_refusals_record_only_the_fixed_safe_failure_kind(caplog) -> None:
    """No student text may enter a durable auxiliary record or a log line."""

    caplog.set_level("DEBUG")
    handler, repo_calls, _native_calls = _native_auxiliary_handler(_GuardedTitleClient())
    asyncio.run(handler._generate_auxiliary(_native_title_job()))

    recorded = " ".join(
        f"{method} {sorted(f'{key}={value}' for key, value in kwargs.items())}"
        for method, kwargs in repo_calls
    )
    recorded += " " + " ".join(record.getMessage() for record in caplog.records)
    for planted in PLANTED:
        assert planted not in recorded
    kind = repo_calls[-1][1]["failure_kind"]
    assert kind == "paid_budget_unavailable" and len(kind) <= 64
