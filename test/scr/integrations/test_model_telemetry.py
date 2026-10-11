"""SQLAlchemy telemetry recorder flows against the guarded disposable MariaDB schema."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.base import utc_now
from scr.DB.models import ModelRun
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.integrations.model_telemetry import (
    ModelInvocation,
    ModelInvocationFinish,
    PromptMessageSnapshot,
    ProviderUsage,
    RequestParametersSnapshot,
    SQLAlchemyModelRunRecorder,
)
from scr.stores.access.backend_client import StudentAccessContext


def _native_model_decision() -> NativeAnswerDecision:
    return NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable",
        fallback_status="none", prompt_version="raven-native-answer-v1",
    )


def _native_invocation() -> ModelInvocation:
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = RavenMessageRef(
        owner_user_id=owner.user_id,
        site="synthetic.test",
        channel_id=f"thread-{uuid4().hex}",
        message_id=f"question-{uuid4().hex}",
    )
    return ModelInvocation(
        run_id=uuid4(),
        chat_id=None,
        kind="answer",
        configured_model="synthetic-model",
        provider="synthetic-provider",
        owner=owner,
        logical_request_id=str(uuid4()),
        native_ref=reference,
        native_source_revision=1,
        prompt_messages=(PromptMessageSnapshot(role="user", content="synthetic question"),),
        request_parameters=RequestParametersSnapshot(model="synthetic-model", max_tokens=16),
    )


def test_a_native_invocation_refuses_a_projected_message_uuid_and_has_no_answer_slot() -> None:
    """``triggering_message_id`` stays only because ``write`` persists it; a native
    run may never carry one.  ``answer_message_id`` had no caller and is gone."""

    with pytest.raises(ValueError, match="cannot carry legacy message UUIDs"):
        replace(_native_invocation(), triggering_message_id=uuid4())
    with pytest.raises(TypeError):
        replace(_native_invocation(), answer_message_id=uuid4())


@pytest.mark.non_rag_mariadb
def test_recorder_start_and_finish_commit_in_separate_transactions(
    migrated_native_schema,
) -> None:
    """``start`` and ``finish`` persist the run; neither binds an answer.

    The callback-time ``bind_native_answer`` step this test used to exercise had
    no caller and was removed on 2026-10-06; a native answer is bound only by
    ``reconcile_native_answer`` (tested below) after a confirmed receipt.
    """
    invocation = _native_invocation()
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    recorder = SQLAlchemyModelRunRecorder(factory)

    assert asyncio.run(recorder.start(invocation)) is True
    assert asyncio.run(
        recorder.finish(
            invocation,
            ModelInvocationFinish(
                outcome="succeeded",
                latency_ms=14,
                gateway_request_id="synthetic-gateway",
                finish_reason="stop",
                usage=ProviderUsage(
                    input_tokens=3,
                    output_tokens=4,
                    total_tokens=7,
                    usage_source="upstream_reported",
                ),
            ),
        )
    ) is True
    with factory() as session:
        stored = session.scalar(select(ModelRun).where(ModelRun.id == invocation.run_id))
        assert stored is not None
        assert (
            stored.outcome,
            stored.raven_source_revision,
            stored.raven_answer_message_id,
            stored.latency_ms,
            stored.total_tokens,
            stored.usage_source,
            stored.finish_reason,
        ) == ("succeeded", 1, None, 14, 7, "upstream_reported", "stop")


class _UnavailableFactory:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise RuntimeError("synthetic database unavailable token=secret\nnot-for-logs")


def test_recorder_returns_false_on_start_failure_and_finish_retries_only_two_short_db_attempts() -> None:
    invocation = _native_invocation()
    unavailable = _UnavailableFactory()
    recorder = SQLAlchemyModelRunRecorder(unavailable)

    assert asyncio.run(recorder.start(invocation)) is False
    assert unavailable.calls == 1
    # This is a terminal-record repair boundary only.  No model client is
    # present or invoked; two failing DB attempts are the bounded contract.
    assert asyncio.run(
        recorder.finish(invocation, ModelInvocationFinish(outcome="uncertain", latency_ms=1))
    ) is False
    assert unavailable.calls == 3


def test_recorder_failure_emits_safe_terminal_timing_without_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    import scr.observability as observability

    emitted: list[dict[str, object]] = []
    capture = lambda template, encoded: emitted.append(json.loads(encoded)) if template == "rag_metric %s" else None
    monkeypatch.setattr(observability.logger, "info", capture)
    monkeypatch.setattr(observability.logger, "error", capture)
    recorder = SQLAlchemyModelRunRecorder(_UnavailableFactory())

    assert asyncio.run(recorder.start(_native_invocation())) is False

    terminal = next(item for item in emitted if item["event"] == "stage_failure")
    assert terminal["stage"] == "analytics_start"
    assert terminal["outcome"] == "failure"
    assert terminal["error_type"] == "RuntimeError"
    assert isinstance(terminal["duration_ms"], int)
    assert "secret" not in json.dumps(emitted)


@pytest.mark.non_rag_mariadb
def test_recorder_unknown_usage_is_persisted_as_null_not_synthetic_zero(migrated_native_schema) -> None:
    invocation = _native_invocation()
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    recorder = SQLAlchemyModelRunRecorder(factory)
    assert asyncio.run(recorder.start(invocation)) is True
    assert asyncio.run(
        recorder.finish(invocation, ModelInvocationFinish(outcome="failed", latency_ms=2, failure_kind="known_rejection"))
    ) is True

    with factory() as session:
        stored = session.get(ModelRun, invocation.run_id)
        assert stored is not None
        assert stored.outcome == "failed"
        assert (stored.input_tokens, stored.output_tokens, stored.total_tokens, stored.cached_tokens, stored.usage_source) == (
            None,
            None,
            None,
            None,
            None,
        )


@pytest.mark.non_rag_mariadb
def test_confirmed_native_receipt_reconciles_the_succeeded_run_without_a_second_model_call(migrated_native_schema) -> None:
    """Exercise the durable native answer lifecycle, not a direct bind call."""
    invocation = _native_invocation()
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    recorder = SQLAlchemyModelRunRecorder(factory)
    job_id = uuid4()
    source = RavenMessageRef(
        owner_user_id=invocation.owner.user_id,
        site=f"synthetic-telemetry-{job_id.hex}.test",
        channel_id=f"thread-{job_id.hex}",
        message_id=f"question-{job_id.hex}",
    )
    invocation = replace(invocation, native_ref=source)
    question = "Synthetic callback-bound answer source"

    with factory() as session:
        repository = RagChatJobRepository(session)
        job = repository.accept_native_answer_in_transaction(
            access=invocation.owner,
            job_id=job_id,
            site=source.site,
            channel_id=source.channel_id,
            question_message_id=source.message_id,
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=10_000,
            owner_queue_limit=10_000,
        )
        # Claim ordering is covered in the ledger suite.  This test owns only
        # one accepted row in a shared disposable schema, so establish its
        # fenced post-claim state directly rather than claiming another test's
        # pending job.
        job.state = "processing"
        job.lease_fence = 1
        job.lease_expires_at = utc_now() + timedelta(seconds=30)
        repository.mark_generation_started(job_id=job_id, lease_fence=job.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=job_id,
            lease_fence=job.lease_fence,
            access=invocation.owner,
            content="Synthetic durable answer",
            answer_decision=_native_model_decision(),
        )
        session.commit()

    # The provider run is recorded before Raven callback delivery.
    invocation = replace(invocation, logical_request_id=str(job_id))
    assert asyncio.run(recorder.start(invocation)) is True
    assert asyncio.run(recorder.finish(invocation, ModelInvocationFinish(outcome="succeeded", latency_ms=3))) is True

    answer = RavenMessageRef(
        owner_user_id=source.owner_user_id,
        site=source.site,
        channel_id=source.channel_id,
        message_id=f"answer-{uuid4().hex}",
    )
    with factory() as session:
        repository = RagChatJobRepository(session)
        job = session.get(type(job), job_id)
        assert job is not None
        job.state = "delivering"
        job.lease_fence += 1
        job.lease_expires_at = utc_now() + timedelta(seconds=30)
        repository.record_native_delivery_receipt(
            job_id=job_id,
            lease_fence=job.lease_fence,
            actual_raven_reply_message_id=answer.message_id,
        )
        session.commit()

    assert asyncio.run(
        recorder.reconcile_native_answer(
            owner=invocation.owner,
            logical_request_id=str(job_id),
            native_answer=answer,
        )
    ) is True
    with factory() as session:
        stored = session.get(ModelRun, invocation.run_id)
        assert stored is not None
        assert stored.raven_answer_message_id == answer.message_id


def _persist_native_answer_job(
    factory: object,
    *,
    owner: StudentAccessContext,
    source: RavenMessageRef,
    job_id,
    reply_id: str,
    delivered: bool,
) -> None:
    """Create a fenced native answer ledger row without invoking a model."""
    question = f"Synthetic source for {job_id}"
    with factory() as session:
        repository = RagChatJobRepository(session)
        job = repository.accept_native_answer_in_transaction(
            access=owner,
            job_id=job_id,
            site=source.site,
            channel_id=source.channel_id,
            question_message_id=source.message_id,
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            # Acceptance can carry a deterministic intended name.  It is not
            # callback evidence until the state reaches delivered.
            raven_reply_message_id=reply_id,
            global_queue_limit=10_000,
            owner_queue_limit=10_000,
        )
        job.state = "processing"
        job.lease_fence = 1
        job.lease_expires_at = utc_now() + timedelta(seconds=30)
        repository.mark_generation_started(job_id=job_id, lease_fence=1)
        repository.persist_native_answer_if_fenced(
            job_id=job_id,
            lease_fence=1,
            access=owner,
            content="Synthetic durable native answer",
            answer_decision=_native_model_decision(),
        )
        if delivered:
            job.state = "delivering"
            job.lease_fence = 2
            job.lease_expires_at = utc_now() + timedelta(seconds=30)
            repository.record_native_delivery_receipt(
                job_id=job_id,
                lease_fence=2,
                actual_raven_reply_message_id=reply_id,
            )
        session.commit()


def _succeeded_native_invocation(*, owner: StudentAccessContext, source: RavenMessageRef, job_id) -> ModelInvocation:
    return ModelInvocation(
        run_id=uuid4(),
        chat_id=None,
        kind="answer",
        configured_model="synthetic-model",
        provider="synthetic-provider",
        owner=owner,
        logical_request_id=str(job_id),
        native_ref=source,
        native_source_revision=1,
    )


@pytest.mark.non_rag_mariadb
def test_native_receipt_reconcile_rejects_pre_delivery_intended_reply(migrated_native_schema) -> None:
    """A reply identifier at acceptance is not callback evidence before delivery."""
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    source = RavenMessageRef(
        owner_user_id=owner.user_id,
        site=f"synthetic-pre-delivery-{job_id.hex}.test",
        channel_id=f"thread-{job_id.hex}",
        message_id=f"question-{job_id.hex}",
    )
    answer = RavenMessageRef(
        owner_user_id=owner.user_id,
        site=source.site,
        channel_id=source.channel_id,
        message_id=f"answer-{job_id.hex}",
    )
    _persist_native_answer_job(
        factory, owner=owner, source=source, job_id=job_id, reply_id=answer.message_id, delivered=False
    )
    recorder = SQLAlchemyModelRunRecorder(factory)
    invocation = _succeeded_native_invocation(owner=owner, source=source, job_id=job_id)
    assert asyncio.run(recorder.start(invocation)) is True
    assert asyncio.run(recorder.finish(invocation, ModelInvocationFinish(outcome="succeeded", latency_ms=1))) is True

    assert asyncio.run(
        recorder.reconcile_native_answer(
            owner=owner,
            logical_request_id=str(job_id),
            native_answer=answer,
        )
    ) is False
    with factory() as session:
        stored = session.get(ModelRun, invocation.run_id)
        assert stored is not None
        assert stored.raven_answer_message_id is None


@pytest.mark.non_rag_mariadb
def test_reconcile_scan_skips_bound_native_run_and_repairs_following_delivered_rows(migrated_native_schema) -> None:
    """A limit-one repair pass must not starve later confirmed native receipts."""
    from datetime import UTC, datetime, timedelta as clock_timedelta

    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    recorder = SQLAlchemyModelRunRecorder(factory)
    entries: list[tuple[ModelInvocation, RavenMessageRef]] = []
    for index in range(3):
        job_id = uuid4()
        source = RavenMessageRef(
            owner_user_id=owner.user_id,
            site=f"synthetic-scan-{job_id.hex}.test",
            channel_id=f"thread-{job_id.hex}",
            message_id=f"question-{job_id.hex}",
        )
        answer = RavenMessageRef(
            owner_user_id=owner.user_id,
            site=source.site,
            channel_id=source.channel_id,
            message_id=f"answer-{job_id.hex}",
        )
        _persist_native_answer_job(
            factory, owner=owner, source=source, job_id=job_id, reply_id=answer.message_id, delivered=True
        )
        invocation = _succeeded_native_invocation(owner=owner, source=source, job_id=job_id)
        assert asyncio.run(recorder.start(invocation)) is True
        assert asyncio.run(recorder.finish(invocation, ModelInvocationFinish(outcome="succeeded", latency_ms=index + 1))) is True
        entries.append((invocation, answer))

    # Make the already-bound run deterministically oldest.  The runs themselves
    # were created through the real recorder; this only controls scanner order.
    with factory() as session:
        base = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
        for offset, (invocation, _answer) in enumerate(entries):
            stored = session.get(ModelRun, invocation.run_id)
            assert stored is not None
            stored.completed_at = base + clock_timedelta(seconds=offset)
        session.commit()

    oldest_invocation, oldest_answer = entries[0]
    assert asyncio.run(
        recorder.reconcile_native_answer(
            owner=owner,
            logical_request_id=oldest_invocation.logical_request_id or "",
            native_answer=oldest_answer,
        )
    ) is True

    # The old predicate selected the already-bound native row because its
    # legacy answer_message_id is naturally NULL.  Each limit-one pass must
    # instead advance to the next confirmed receipt.
    assert asyncio.run(recorder.reconcile_raven_answer_binds(limit=1)) == 1
    assert asyncio.run(recorder.reconcile_raven_answer_binds(limit=1)) == 1

    with factory() as session:
        bound = [session.get(ModelRun, invocation.run_id) for invocation, _answer in entries]
        assert all(run is not None for run in bound)
        assert [run.raven_answer_message_id for run in bound] == [
            answer.message_id for _invocation, answer in entries
        ]


@pytest.mark.non_rag_mariadb
def test_reconcile_scan_does_not_starve_delivered_job_behind_more_than_one_hundred_dangling_runs(
    migrated_native_schema,
) -> None:
    """DB eligibility excludes dangling runs before the bounded repair limit."""
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    recorder = SQLAlchemyModelRunRecorder(factory)

    # These succeeded receipts have no durable job. They must not consume the
    # scanner's first 100 rows indefinitely while a delivered answer waits.
    for _ in range(101):
        stale_job_id = uuid4()
        stale_source = RavenMessageRef(
            owner_user_id=owner.user_id,
            site=f"synthetic-dangling-{stale_job_id.hex}.test",
            channel_id=f"thread-{stale_job_id.hex}",
            message_id=f"question-{stale_job_id.hex}",
        )
        stale = _succeeded_native_invocation(owner=owner, source=stale_source, job_id=stale_job_id)
        assert asyncio.run(recorder.start(stale)) is True
        assert asyncio.run(recorder.finish(stale, ModelInvocationFinish(outcome="succeeded", latency_ms=1))) is True

    job_id = uuid4()
    source = RavenMessageRef(
        owner_user_id=owner.user_id,
        site=f"synthetic-eligible-{job_id.hex}.test",
        channel_id=f"thread-{job_id.hex}",
        message_id=f"question-{job_id.hex}",
    )
    answer = RavenMessageRef(
        owner_user_id=owner.user_id,
        site=source.site,
        channel_id=source.channel_id,
        message_id=f"answer-{job_id.hex}",
    )
    _persist_native_answer_job(factory, owner=owner, source=source, job_id=job_id, reply_id=answer.message_id, delivered=True)
    conflicting_source = RavenMessageRef(
        owner_user_id=owner.user_id,
        site=f"synthetic-conflict-{job_id.hex}.test",
        channel_id=f"thread-conflict-{job_id.hex}",
        message_id=f"question-conflict-{job_id.hex}",
    )
    conflicting = _succeeded_native_invocation(owner=owner, source=conflicting_source, job_id=job_id)
    assert asyncio.run(recorder.start(conflicting)) is True
    assert asyncio.run(recorder.finish(conflicting, ModelInvocationFinish(outcome="succeeded", latency_ms=1))) is True
    eligible = _succeeded_native_invocation(owner=owner, source=source, job_id=job_id)
    assert asyncio.run(recorder.start(eligible)) is True
    assert asyncio.run(recorder.finish(eligible, ModelInvocationFinish(outcome="succeeded", latency_ms=1))) is True

    assert asyncio.run(recorder.reconcile_raven_answer_binds(limit=1)) == 1
    with factory() as session:
        repaired = session.get(ModelRun, eligible.run_id)
        mismatched = session.get(ModelRun, conflicting.run_id)
        assert repaired is not None
        assert repaired.raven_answer_message_id == answer.message_id
        assert mismatched is not None
        assert mismatched.raven_answer_message_id is None
