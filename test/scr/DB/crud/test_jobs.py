"""Real native acceptance writer against disposable MariaDB."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.integrations.raven_job_service import _accepted_to_claim_ms
from scr.stores.access.backend_client import StudentAccessContext


def _model_decision() -> NativeAnswerDecision:
    """Explicit server-derived terminal metadata for direct ledger fixtures."""
    return NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable",
        fallback_status="none", prompt_version="raven-native-answer-v1",
    )


def _no_context_decision() -> NativeAnswerDecision:
    return NativeAnswerDecision(
        outcome="no_context", finish_reason=None, citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable",
        fallback_status="no_context", prompt_version="raven-native-library-answer-v1",
    )


@pytest.mark.non_rag_mariadb
def test_accept_native_answer_commits_exact_revision_and_digest(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    question = "synthetic native question"
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        job = RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access, job_id=job_id, site="synthetic.test", channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}", source_revision=1, question=question,
            question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
            global_queue_limit=10_000, owner_queue_limit=10_000,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = session.get(type(job), job_id)
        assert stored is not None
        assert (stored.chat_id, stored.reply_message_id, stored.source_revision, stored.question_digest) == (None, None, 1, sha256(question.encode()).hexdigest())


@pytest.mark.non_rag_mariadb
def test_native_acceptance_durably_preserves_first_server_correlation_across_replay(
    migrated_native_schema,
) -> None:
    """A replay gets the accepted job without replacing its root trace lineage."""

    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "synthetic correlation question"
    common = dict(
        access=access,
        job_id=job_id,
        site="synthetic-correlation.test",
        channel_id=f"thread-{job_id.hex}",
        question_message_id=f"source-{job_id.hex}",
        source_revision=1,
        question=question,
        question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=None,
        global_queue_limit=100,
        owner_queue_limit=100,
    )
    first = dict(
        request_id="01234567-89ab-4def-8123-456789abcdef",
        trace_id="0123456789abcdef0123456789abcdef",
        traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
    )
    replay = dict(
        request_id="fedcba98-7654-4c10-8fed-cba987654321",
        trace_id="fedcba9876543210fedcba9876543210",
        traceparent="00-fedcba9876543210fedcba9876543210-fedcba9876543210-01",
    )
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(**common, **first)
        session.commit()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        assert repository.accept_native_answer_in_transaction(**common, **replay).id == job_id
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (stored.request_id, stored.trace_id, stored.traceparent) == (
            first["request_id"],
            first["trace_id"],
            first["traceparent"],
        )


@pytest.mark.non_rag_mariadb
def test_native_legacy_correlation_columns_remain_null_when_unprovided(migrated_native_schema) -> None:
    """Pre-observability and legacy-compatible acceptance rows remain readable."""

    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "synthetic nullable lineage question"
    with Session(migrated_native_schema) as session:
        RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-null-correlation.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=0,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (stored.request_id, stored.trace_id, stored.traceparent) == (None, None, None)


@pytest.mark.non_rag_mariadb
def test_mariadb_claim_normalizes_utc_acceptance_for_worker_queue_timing(migrated_native_schema) -> None:
    """A MariaDB DATETIME comes back naive but the detached worker DTO is UTC-aware."""

    from types import SimpleNamespace

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "Synthetic queue timing question"
    with Session(migrated_native_schema) as session:
        RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-queue-timing.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        claimed = RagChatJobRepository(session).claim_next_generation(lease_seconds=30, native_only=True)
        assert claimed is not None and claimed.id == job_id
        assert claimed.accepted_at.tzinfo is UTC
        # The supplied reference makes the worker-side duration assertion
        # deterministic while retaining a real MariaDB readback as its input.
        assert _accepted_to_claim_ms(
            SimpleNamespace(accepted_at=claimed.accepted_at),
            now=claimed.accepted_at + timedelta(milliseconds=250),
        ) == 250

@pytest.mark.non_rag_mariadb
def test_native_acceptance_replay_is_idempotent_but_same_job_id_cannot_change_source(migrated_native_schema) -> None:
    from scr.DB.crud.jobs import JobConflict

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    site = "synthetic.test"
    channel = f"thread-{job_id.hex}"
    source = f"source-{job_id.hex}"
    question = "synthetic immutable source"
    digest = sha256(question.encode()).hexdigest()
    kwargs = dict(
        access=access, job_id=job_id, site=site, channel_id=channel,
        question_message_id=source, source_revision=1, question=question,
        question_digest=digest, raven_reply_message_id=None,
        global_queue_limit=10_000, owner_queue_limit=10_000,
    )
    with Session(migrated_native_schema) as session:
        first = RagChatJobRepository(session).accept_native_answer_in_transaction(**kwargs)
        first_id = first.id
        session.commit()
    with Session(migrated_native_schema) as session:
        replay = RagChatJobRepository(session).accept_native_answer_in_transaction(**kwargs)
        replay_id = replay.id
        session.commit()
    assert replay_id == first_id == job_id

    with Session(migrated_native_schema) as session:
        changed = dict(kwargs, question="changed source", question_digest=sha256(b"changed source").hexdigest())
        with pytest.raises(JobConflict, match="immutable|different|conflict"):
            RagChatJobRepository(session).accept_native_answer_in_transaction(**changed)
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_native_generation_and_delivery_fences_preserve_one_durable_answer(migrated_native_schema) -> None:
    """A stale worker cannot overwrite or deliver an answer after its fence changes."""

    from scr.DB.crud.jobs import JobLeaseLost
    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    site, channel = "synthetic-fence.test", f"thread-{job_id.hex}"
    question, answer = "Synthetic fenced question", "Synthetic fenced answer"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site=site, channel_id=channel,
            question_message_id=f"question-{job_id.hex}", source_revision=1,
            question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claimed = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claimed is not None and claimed.id == job_id
        repository.mark_generation_started(job_id=job_id, lease_fence=claimed.lease_fence)
        with pytest.raises(JobLeaseLost, match="lease"):
            repository.persist_native_answer_if_fenced(
                job_id=job_id, lease_fence=claimed.lease_fence + 1, access=access, content=answer,
                answer_decision=_model_decision(),
            )
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claimed.lease_fence, access=access, content=answer,
            answer_decision=_model_decision(),
        )
        assert repository.claim_next_generation(lease_seconds=30, native_only=True) is None
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None and delivery.id == job_id
        with pytest.raises(JobLeaseLost, match="lease"):
            repository.record_native_delivery_receipt(
                job_id=job_id, lease_fence=delivery.lease_fence + 1,
                actual_raven_reply_message_id=f"answer-{job_id.hex}",
            )
        repository.record_native_delivery_receipt(
            job_id=job_id, lease_fence=delivery.lease_fence,
            actual_raven_reply_message_id=f"answer-{job_id.hex}",
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (
            stored.state, stored.attempts, stored.answer_content,
            stored.answer_content_digest, stored.raven_reply_message_id,
            stored.chat_id, stored.reply_message_id, stored.lease_expires_at,
            stored.pre_dispatch_retry_count,
        ) == (
            "delivered", 2, answer, sha256(answer.encode()).hexdigest(),
            f"answer-{job_id.hex}", None, None, None, 0,
        )
        repository = RagChatJobRepository(session)
        available = repository.get_owned_native_answer_decision_for_reply(
            access=access, site=site, channel_id=channel,
            raven_reply_message_id=f"answer-{job_id.hex}",
        )
        assert available.state == "available"
        assert available.answer_decision == _model_decision()
        assert repository.get_owned_native_answer_decision_for_reply(
            access=StudentAccessContext("other.synthetic@example.invalid", "student", ()),
            site=site, channel_id=channel, raven_reply_message_id=f"answer-{job_id.hex}",
        ).state == "none"
        # A receipt-bound reply may still be in the delivery transaction.  It
        # is the only durable case the bridge may retry, never an arbitrary
        # latest answer in the channel.
        stored.state = "delivering"
        session.flush()
        assert repository.get_owned_native_answer_decision_for_reply(
            access=access, site=site, channel_id=channel,
            raven_reply_message_id=f"answer-{job_id.hex}",
        ).state == "pending"


@pytest.mark.non_rag_mariadb
def test_native_channel_waits_for_confirmed_receipt_but_not_other_channels_or_terminal_failure(
    migrated_native_schema,
) -> None:
    """A native follow-up cannot omit a persisted-but-unconfirmed Raven reply."""

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site = "synthetic-channel-order.test"
    first_id, second_id, other_channel_id, failed_id, after_failed_id = (uuid4() for _ in range(5))
    channel = f"thread-{first_id.hex}"

    def accept(repository, job_id, *, channel_id: str, label: str) -> None:
        question = f"Synthetic {label} question"
        repository.accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site=site,
            channel_id=channel_id,
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )

    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        accept(repository, first_id, channel_id=channel, label="first")
        accept(repository, second_id, channel_id=channel, label="second")
        first = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert first is not None and first.id == first_id
        repository.mark_generation_started(job_id=first_id, lease_fence=first.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=first_id, lease_fence=first.lease_fence, access=access, content="Persisted first answer",
            answer_decision=_model_decision(),
        )
        # ``answered`` has durable local text but no Raven reply yet.
        assert repository.claim_next_generation(lease_seconds=30, native_only=True) is None
        # The mixed maintenance claim (``native_only=None``) was retired with
        # the projection; it is refused, never silently widened or narrowed.
        for retired in (None, False):
            with pytest.raises(ValueError, match="legacy projection claim was retired"):
                repository.claim_next_generation(lease_seconds=30, native_only=retired)
            with pytest.raises(ValueError, match="legacy projection claim was retired"):
                repository.claim_next_delivery(lease_seconds=30, native_only=retired)
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None and delivery.id == first_id
        # A callback currently in flight is still absent from trusted history.
        assert repository.claim_next_generation(lease_seconds=30, native_only=True) is None

        # An independent native conversation remains available while the
        # first channel awaits a callback receipt.
        accept(repository, other_channel_id, channel_id=f"thread-{other_channel_id.hex}", label="independent")
        other = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert other is not None and other.id == other_channel_id
        repository.fail_pre_dispatch(
            job_id=other_channel_id, lease_fence=other.lease_fence, failure_kind="source_denied"
        )

        repository.record_native_delivery_receipt(
            job_id=first_id,
            lease_fence=delivery.lease_fence,
            actual_raven_reply_message_id=f"reply-{first_id.hex}",
        )
        second = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert second is not None and second.id == second_id
        repository.fail_pre_dispatch(
            job_id=second_id, lease_fence=second.lease_fence, failure_kind="source_denied"
        )

        # A terminal prior failure releases the following question normally.
        failed_channel = f"thread-{failed_id.hex}"
        accept(repository, failed_id, channel_id=failed_channel, label="failed")
        accept(repository, after_failed_id, channel_id=failed_channel, label="after-failed")
        failed = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert failed is not None and failed.id == failed_id
        repository.fail_pre_dispatch(
            job_id=failed_id, lease_fence=failed.lease_fence, failure_kind="source_denied"
        )
        after_failed = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert after_failed is not None and after_failed.id == after_failed_id
        repository.fail_pre_dispatch(
            job_id=after_failed_id, lease_fence=after_failed.lease_fence, failure_kind="source_denied"
        )

        # An uncertain prior answer is never claimed again, so it releases the
        # following question exactly like a terminal failure.
        uncertain_id, after_uncertain_id = uuid4(), uuid4()
        uncertain_channel = f"thread-{uncertain_id.hex}"
        accept(repository, uncertain_id, channel_id=uncertain_channel, label="uncertain")
        accept(repository, after_uncertain_id, channel_id=uncertain_channel, label="after-uncertain")
        uncertain = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert uncertain is not None and uncertain.id == uncertain_id
        repository.mark_generation_started(job_id=uncertain_id, lease_fence=uncertain.lease_fence)
        repository.mark_ambiguous_failure(
            job_id=uncertain_id, lease_fence=uncertain.lease_fence, failure_kind="generation_lease_expired"
        )
        after_uncertain = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert after_uncertain is not None and after_uncertain.id == after_uncertain_id
        session.commit()


@pytest.mark.non_rag_mariadb
def test_native_stale_delivery_terminal_releases_a_newer_revision_of_the_same_source(
    migrated_native_schema,
) -> None:
    """A stale callback terminalizes its old revision without blocking the edit."""

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site = "synthetic-stale-revision.test"
    channel = "thread-stale-revision"
    source = "source-stale-revision"
    old_id, revised_id = uuid4(), uuid4()

    def accept(repository, job_id, revision: int, text: str) -> None:
        repository.accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site=site,
            channel_id=channel,
            question_message_id=source,
            source_revision=revision,
            question=text,
            question_digest=sha256(text.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )

    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        accept(repository, old_id, 1, "Synthetic original source")
        accept(repository, revised_id, 2, "Synthetic edited source")
        old = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert old is not None and old.id == old_id
        repository.mark_generation_started(job_id=old_id, lease_fence=old.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=old_id, lease_fence=old.lease_fence, access=access, content="Old local answer",
            answer_decision=_model_decision(),
        )
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None and delivery.id == old_id
        repository.fail_delivery_terminal(
            job_id=old_id, lease_fence=delivery.lease_fence, failure_kind="source_stale"
        )
        revised = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert revised is not None and revised.id == revised_id
        session.commit()


@pytest.mark.non_rag_mariadb
def test_native_receipt_coalesces_summary_for_the_matching_revision_and_creates_no_title(
    migrated_native_schema,
) -> None:
    """Receipt follow-ups use the delivered source revision; no title job is created (2026-11-02)."""

    from scr.DB.crud.memory import ChatMemoryRepository
    from scr.DB.models import RagChatJob
    from scr.integrations.raven_job_contract import deterministic_generation_job_id

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    answer_job_id, summary_job_id = uuid4(), uuid4()
    site, channel = "synthetic-followup.test", f"thread-{answer_job_id.hex}"
    question_id, question, answer = f"question-{answer_job_id.hex}", "First synthetic question", "Synthetic answer"
    title_job_id = deterministic_generation_job_id("title", site, channel, f"title:{channel}")
    correlation = {
        "request_id": "01234567-89ab-4def-8123-456789abcdef",
        "trace_id": "0123456789abcdef0123456789abcdef",
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
    }
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=access, state_id=uuid4(), site=site, channel_id=channel, enable_default_title=True,
        )
        repository.accept_native_answer_in_transaction(
            access=access, job_id=answer_job_id, site=site, channel_id=channel,
            question_message_id=question_id, source_revision=1, question=question,
            question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
            global_queue_limit=100, owner_queue_limit=100, **correlation,
        )
        generation = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert generation is not None and generation.id == answer_job_id
        repository.mark_generation_started(job_id=answer_job_id, lease_fence=generation.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=answer_job_id, lease_fence=generation.lease_fence, access=access, content=answer,
            answer_decision=_model_decision(),
        )
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery is not None and delivery.id == answer_job_id
        repository.record_native_delivery_receipt_and_enqueue_followups(
            job_id=answer_job_id, lease_fence=delivery.lease_fence, access=access,
            actual_raven_reply_message_id=f"answer-{answer_job_id.hex}", summary_job_id=summary_job_id,
        )
        coalesced = repository.accept_or_coalesce_native_summary(
            access=access, job_id=uuid4(), site=site, channel_id=channel,
            question_message_id=question_id, source_revision=1, question=question,
        )
        coalesced_id = coalesced.id
        session.commit()

    with Session(migrated_native_schema) as session:
        answer_job = session.get(RagChatJob, answer_job_id)
        summary_job = session.get(RagChatJob, summary_job_id)
        assert answer_job is not None and summary_job is not None
        assert session.get(RagChatJob, title_job_id) is None
        assert (
            answer_job.state, answer_job.source_revision, answer_job.raven_reply_message_id,
            summary_job.kind, summary_job.state, summary_job.source_revision, summary_job.summary_coalesce_version,
            (answer_job.request_id, answer_job.trace_id, answer_job.traceparent),
            (summary_job.request_id, summary_job.trace_id, summary_job.traceparent),
            coalesced_id,
        ) == (
            "delivered", 1, f"answer-{answer_job_id.hex}",
            "summary", "pending", 1, 1,
            (correlation["request_id"], correlation["trace_id"], correlation["traceparent"]),
            (correlation["request_id"], correlation["trace_id"], correlation["traceparent"]),
            summary_job_id,
        )


def test_a_title_job_is_no_longer_accepted() -> None:
    """Title jobs are not created any more (owner, 2026-11-02); stored rows stay valid."""
    with pytest.raises(ValueError, match="must be summary"):
        RagChatJobRepository(None).accept_native_generation_job(
            access=StudentAccessContext("synthetic.student@example.invalid", "student", ()),
            job_id=uuid4(), kind="title", site="synthetic.test", channel_id="thread-a",
            question_message_id="title:thread-a", question=None,
        )


@pytest.mark.non_rag_mariadb
def test_native_uncertain_and_pre_dispatch_transitions_are_fenced_and_owner_scoped(
    migrated_native_schema,
) -> None:
    """Only definite pre-dispatch failures retry; ambiguous work needs owner cancellation."""

    from datetime import datetime, timedelta

    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())

    def accept(repository, *, job_id, source):
        question = f"Synthetic {source}"
        return repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site="synthetic-state.test", channel_id=f"thread-{job_id.hex}",
            question_message_id=source, source_revision=1, question=question,
            question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
            global_queue_limit=100, owner_queue_limit=100,
        )

    uncertain_id, retry_id = uuid4(), uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        accept(repository, job_id=uncertain_id, source="uncertain-source")
        # Acceptance records the real current UTC time.  Anchor this scenario
        # just after it instead of using a historical fixed clock that makes
        # a freshly accepted job unavailable to the claim query.
        now = datetime.now() + timedelta(seconds=1)
        uncertain_claim = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
        assert uncertain_claim is not None and uncertain_claim.id == uncertain_id
        repository.mark_generation_started(job_id=uncertain_id, lease_fence=uncertain_claim.lease_fence, now=now)
        repository.mark_ambiguous_failure(
            job_id=uncertain_id, lease_fence=uncertain_claim.lease_fence,
            failure_kind="transport", now=now + timedelta(seconds=1),
        )
        assert repository.cancel_uncertain_answer(
            access=other, site="synthetic-state.test", channel_id=f"thread-{uncertain_id.hex}",
            question_message_id="uncertain-source", source_revision=1, now=now + timedelta(seconds=2),
        ) is False
        assert repository.cancel_uncertain_answer(
            access=access, site="synthetic-state.test", channel_id=f"thread-{uncertain_id.hex}",
            question_message_id="uncertain-source", source_revision=1, now=now + timedelta(seconds=2),
        ) is True

        accept(repository, job_id=retry_id, source="retry-source")
        retry_claim = repository.claim_next_generation(lease_seconds=30, now=now + timedelta(seconds=3), native_only=True)
        assert retry_claim is not None and retry_claim.id == retry_id
        repository.reschedule_pre_dispatch(
            job_id=retry_id, lease_fence=retry_claim.lease_fence, delay_seconds=5,
            failure_kind="source_denied", counts_as_provider_rejection=False,
            max_provider_rejections=3, max_pre_dispatch_elapsed_seconds=900, now=now + timedelta(seconds=3),
        )
        retry_claim = repository.claim_next_generation(lease_seconds=30, now=now + timedelta(seconds=8), native_only=True)
        assert retry_claim is not None and retry_claim.id == retry_id
        repository.mark_generation_started(job_id=retry_id, lease_fence=retry_claim.lease_fence, now=now + timedelta(seconds=8))
        repository.reschedule_known_rejection(
            job_id=retry_id, lease_fence=retry_claim.lease_fence, delay_seconds=7,
            failure_kind="gateway_admission", counts_as_provider_rejection=True,
            max_provider_rejections=3, max_pre_dispatch_elapsed_seconds=900, now=now + timedelta(seconds=9),
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        uncertain = session.get(RagChatJob, uncertain_id)
        retried = session.get(RagChatJob, retry_id)
        assert uncertain is not None and retried is not None
        assert (uncertain.state, uncertain.failure_kind, uncertain.generation_started_at, uncertain.lease_expires_at) == (
            "failed", "cancelled", now, None
        )
        assert (
            retried.state, retried.failure_kind, retried.generation_started_at,
            retried.lease_expires_at, retried.available_at,
        ) == (
            "pending", "gateway_admission", None, None, now + timedelta(seconds=16),
        )


@pytest.mark.non_rag_mariadb
def test_native_pre_dispatch_retry_budget_is_fenced_and_does_not_use_delivery_attempts(
    migrated_native_schema,
) -> None:
    """Only confirmed no-provider admission failures consume the generation budget."""

    from datetime import datetime, timedelta

    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    # Derived from the stored row below, never a literal date: ``available_at``
    # is set by the server clock, so a pinned past ``now`` makes
    # ``available_at <= now`` unsatisfiable the day the real clock passes it.
    now: datetime
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        question = "Synthetic pre-dispatch budget question"
        repository.accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-retry.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        session.flush()
        accepted = session.get(RagChatJob, job_id)
        assert accepted is not None
        now = accepted.available_at
        # An accepted-but-never-claimed item has no elapsed budget yet.
        claim = repository.claim_next_generation(
            lease_seconds=30, now=now + timedelta(days=3), native_only=True
        )
        assert claim is not None
        assert repository.fail_pre_dispatch_if_budget_exhausted(
            job_id=job_id,
            lease_fence=claim.lease_fence,
            max_pre_dispatch_elapsed_seconds=900,
            now=now + timedelta(days=3),
        ) is False
        # Channel contention is a pre-dispatch defer but does not consume a
        # confirmed Gateway-admission allowance.
        assert repository.reschedule_pre_dispatch(
            job_id=job_id,
            lease_fence=claim.lease_fence,
            delay_seconds=0,
            failure_kind="channel_busy",
            counts_as_provider_rejection=False,
            max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=900,
            now=now + timedelta(days=3),
        ) is PreDispatchRescheduleResult.REQUEUED
        for failure_number in range(1, 4):
            claim = repository.claim_next_generation(
                lease_seconds=30, now=now + timedelta(days=3, seconds=failure_number), native_only=True
            )
            assert claim is not None
            repository.mark_generation_started(
                job_id=job_id,
                lease_fence=claim.lease_fence,
                now=now + timedelta(days=3, seconds=failure_number),
            )
            outcome = repository.reschedule_known_rejection(
                job_id=job_id,
                lease_fence=claim.lease_fence,
                delay_seconds=0,
                failure_kind="gateway_admission_rejected",
                counts_as_provider_rejection=True,
                max_provider_rejections=3,
                max_pre_dispatch_elapsed_seconds=900,
                now=now + timedelta(days=3, seconds=failure_number),
            )
            assert outcome is (
                PreDispatchRescheduleResult.EXHAUSTED
                if failure_number == 3
                else PreDispatchRescheduleResult.REQUEUED
            )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (
            stored.state,
            stored.failure_kind,
            stored.pre_dispatch_retry_count,
            stored.attempts,
            stored.completed_at is not None,
            stored.lease_expires_at,
        ) == ("failed", "pre_dispatch_retry_exhausted", 3, 4, True, None)


@pytest.mark.non_rag_mariadb
def test_new_native_summary_coalesce_cycle_resets_only_its_pre_dispatch_budget(migrated_native_schema) -> None:
    """A newer delivered-answer summary intent gets a fresh auxiliary budget."""

    from scr.DB.crud.memory import ChatMemoryRepository
    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic-summary-budget.test", f"thread-{uuid4().hex}"
    state_id, summary_id = uuid4(), uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=access, state_id=state_id, site=site, channel_id=channel, enable_default_title=False
        )
        summary = repository.accept_or_coalesce_native_summary(
            access=access,
            job_id=summary_id,
            site=site,
            channel_id=channel,
            question_message_id=f"source-{summary_id.hex}",
            source_revision=1,
            question="first summary context",
        )
        summary.pre_dispatch_retry_count = 2
        summary.first_pre_dispatch_at = datetime(2026, 10, 3, 12, 0)
        # This method is reached only by a later durable-answer follow-up;
        # it advances coalesce generation and gives that new cycle a budget.
        coalesced = repository.accept_or_coalesce_native_summary(
            access=access,
            job_id=uuid4(),
            site=site,
            channel_id=channel,
            question_message_id=f"later-source-{summary_id.hex}",
            source_revision=1,
            question="later summary context",
        )
        assert coalesced.id == summary_id
        assert (coalesced.summary_coalesce_version, coalesced.pre_dispatch_retry_count, coalesced.first_pre_dispatch_at) == (
            1,
            0,
            None,
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, summary_id)
        assert stored is not None
        assert (stored.summary_coalesce_version, stored.pre_dispatch_retry_count, stored.first_pre_dispatch_at) == (1, 0, None)


@pytest.mark.non_rag_mariadb
def test_pre_dispatch_elapsed_budget_terminalizes_before_any_later_provider_stage(migrated_native_schema) -> None:
    """Non-Gateway deferrals cannot keep a claimed job pending forever."""

    from datetime import datetime, timedelta

    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    # See the sibling pre-dispatch test: ``now`` is read from the accepted row.
    now: datetime
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        question = "Synthetic delayed pre-dispatch question"
        repository.accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-elapsed.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        session.flush()
        accepted = session.get(RagChatJob, job_id)
        assert accepted is not None
        now = accepted.available_at
        claim = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
        assert claim is not None
        repository.reschedule_pre_dispatch(
            job_id=job_id,
            lease_fence=claim.lease_fence,
            delay_seconds=0,
            failure_kind="native_history_unavailable",
            counts_as_provider_rejection=False,
            max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=30,
            now=now,
        )
        claim = repository.claim_next_generation(
            lease_seconds=30, now=now + timedelta(seconds=31), native_only=True
        )
        assert claim is not None
        assert repository.fail_pre_dispatch_if_budget_exhausted(
            job_id=job_id,
            lease_fence=claim.lease_fence,
            max_pre_dispatch_elapsed_seconds=30,
            now=now + timedelta(seconds=31),
        ) is True
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (
            stored.state,
            stored.failure_kind,
            stored.pre_dispatch_retry_count,
            stored.completed_at is not None,
            stored.generation_started_at,
        ) == ("failed", "pre_dispatch_retry_exhausted", 0, True, None)

@pytest.mark.non_rag_mariadb
def test_native_library_selection_binds_one_course_and_snapshots_each_answer(migrated_native_schema) -> None:
    """A native channel cannot change or omit its selected course after binding."""

    from scr.DB.models import RagChatJob, UserMemoryFact
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.DB.crud.jobs import JobConflict

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    course = "course/" + "a" * 64
    other_course = "course/" + "b" * 64
    chapter = "academic:chapter:one"
    first_id, second_id = uuid4(), uuid4()
    first_question, second_question = "library question one", "library question two"
    common = dict(
        access=access,
        site="synthetic-library.test",
        channel_id=f"thread-{first_id.hex}",
        source_revision=1,
        raven_reply_message_id=None,
        global_queue_limit=100,
        owner_queue_limit=100,
    )
    selection = NativeLibrarySelection.from_values(course_ref=course, chapter_refs=[chapter])

    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        first = repository.accept_native_answer_in_transaction(
            **common,
            job_id=first_id,
            question_message_id=f"source-{first_id.hex}",
            question=first_question,
            question_digest=sha256(first_question.encode()).hexdigest(),
            library_selection=selection,
        )
        assert repository.accept_native_answer_in_transaction(
            **common,
            job_id=first_id,
            question_message_id=f"source-{first_id.hex}",
            question=first_question,
            question_digest=sha256(first_question.encode()).hexdigest(),
            library_selection=selection,
        ).id == first.id
        with pytest.raises(JobConflict):
            repository.accept_native_answer_in_transaction(
                **common,
                job_id=first_id,
                question_message_id=f"source-{first_id.hex}",
                question=first_question,
                question_digest=sha256(first_question.encode()).hexdigest(),
                library_selection=NativeLibrarySelection.from_values(
                    course_ref=course, chapter_refs=["academic:chapter:two"]
                ),
            )
        second = repository.accept_native_answer_in_transaction(
            **common,
            job_id=second_id,
            question_message_id=f"source-{second_id.hex}",
            question=second_question,
            question_digest=sha256(second_question.encode()).hexdigest(),
            library_selection=selection,
        )
        with pytest.raises(ValueError, match="requires a library selection"):
            repository.accept_native_answer_in_transaction(
                **common,
                job_id=uuid4(),
                question_message_id=f"source-{uuid4().hex}",
                question="null selection cannot bypass course",
                question_digest=sha256(b"null selection cannot bypass course").hexdigest(),
            )
        changed_scope = repository.accept_native_answer_in_transaction(
            **common,
            job_id=uuid4(),
            question_message_id=f"source-{uuid4().hex}",
            question="other course starts a new scope",
            question_digest=sha256(b"other course starts a new scope").hexdigest(),
            library_selection=NativeLibrarySelection.from_values(course_ref=other_course),
        )
        changed_scope_id = changed_scope.id
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, first_id)
        assert stored is not None
        assert (
            stored.rag_library_selection_json,
            stored.rag_library_selection_digest,
            stored.rag_library_selection_version,
        ) == (selection.canonical_json, selection.digest, 1)
        state = session.scalar(
            __import__("sqlalchemy").select(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_site == common["site"],
                UserMemoryFact.raven_channel_id == common["channel_id"],
            )
        )
        assert state is not None
        assert (state.rag_library_course_ref, state.rag_library_selection_version) == (other_course, 2)
        assert session.get(RagChatJob, second_id).rag_library_selection_digest == selection.digest
        assert session.get(RagChatJob, changed_scope_id).rag_library_selection_version == 2


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("outcome", ["no_context", "clarification"])
def test_native_no_context_answer_never_marks_provider_generation(migrated_native_schema, outcome) -> None:
    """No-source selections answer from the processing fence without a model attempt."""
    from scr.DB.models import RagChatJob

    from dataclasses import replace
    decision = replace(_no_context_decision(), outcome=outcome, fallback_status=outcome)
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "selected source has no context"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site="synthetic-no-context.test",
            channel_id=f"thread-{job_id.hex}", question_message_id=f"source-{job_id.hex}",
            source_revision=1, question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None
        repository.persist_native_no_context_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access,
            content="No selected source contains this topic.",
            answer_decision=decision,
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        status = RagChatJobRepository(session).get_owned_answer_job(
            access=access,
            site="synthetic-no-context.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
        )
        assert status is not None
        assert (
            stored.state, stored.answer_reason, stored.answer_content,
            stored.generation_started_at, stored.failure_kind,
        ) == (
            "answered", outcome, "No selected source contains this topic.",
            None, None,
        )
        assert status.answer_decision == decision


@pytest.mark.non_rag_mariadb
def test_native_library_deadline_is_accepted_at_bound_across_reclaim_cycles(migrated_native_schema) -> None:
    """A selected query cannot gain another 600-second window on reclaim."""

    from datetime import timedelta

    from scr.DB.models import RagChatJob
    from scr.DB.models.base import normalize_utc
    from scr.DB.schemas.native_library import NativeLibrarySelection

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    course = "course/" + "d" * 64
    question = "Synthetic fixed local-query deadline"
    selection = NativeLibrarySelection.from_values(course_ref=course, chapter_refs=["academic:deadline"])
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        accepted = repository.accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-local-deadline.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
            library_selection=selection,
        )
        session.flush()
        accepted_at = accepted.accepted_at
        assert accepted_at is not None
        # A first no-provider retry must not affect the immutable deadline.
        first = repository.claim_next_generation(
            lease_seconds=30, now=accepted_at + timedelta(seconds=10), native_only=True
        )
        assert first is not None
        repository.reschedule_pre_dispatch(
            job_id=job_id,
            lease_fence=first.lease_fence,
            delay_seconds=0,
            failure_kind="library_context_transient",
            counts_as_provider_rejection=True,
            max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=900,
            now=accepted_at + timedelta(seconds=10),
        )
        reclaimed = repository.claim_next_generation(
            lease_seconds=30, now=accepted_at + timedelta(seconds=601), native_only=True
        )
        assert reclaimed is not None
        assert repository.fail_native_library_pre_dispatch_if_deadline_exhausted(
            job_id=job_id,
            lease_fence=reclaimed.lease_fence,
            accepted_deadline=normalize_utc(accepted_at) + timedelta(seconds=600),
            now=accepted_at + timedelta(seconds=601),
        ) is True
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert stored is not None
        assert (
            stored.state,
            stored.failure_kind,
            stored.generation_started_at,
            stored.completed_at is not None,
            stored.lease_expires_at,
        ) == ("failed", "native_library_e2e_deadline_exceeded", None, True, None)


@pytest.mark.non_rag_mariadb
@pytest.mark.non_rag_mariadb
def test_native_visual_observation_decision_survives_durable_reopen(migrated_native_schema) -> None:
    """A service-owned image observation remains distinguishable after reopen."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "What is visible?"
    decision = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-image-observation-v1",
        observation_kind="visual_observation",
    )
    site, channel = "synthetic-visual.test", f"thread-{job_id.hex}"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
            question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None
        repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access,
            content="A circular bright area is visible.", answer_decision=decision,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = RagChatJobRepository(session).get_owned_answer_job(
            access=access, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
        )
        assert stored is not None
        assert stored.answer_decision == decision
        assert stored.answer_decision.observation_kind == "visual_observation"

@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("kind", ["image_interpretation", "clarification"])
def test_v3_image_decision_survives_durable_reopen_and_owner_boundary(migrated_native_schema, kind) -> None:
    """A service-owned image observation remains distinguishable after reopen."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "What is visible?"
    decision = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-image-interpretation-v3",
        response_kind=kind,
    )
    site, channel = "synthetic-visual.test", f"thread-{job_id.hex}"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
            question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None
        repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access,
            content="A circular bright area is visible.", answer_decision=decision,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = RagChatJobRepository(session).get_owned_answer_job(
            access=access, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
        )
        assert stored is not None
        assert stored.answer_decision == decision
        assert stored.answer_decision.response_kind == kind
        assert stored.answer_decision.observation_kind is None
        assert RagChatJobRepository(session).get_owned_answer_job(
            access=StudentAccessContext("foreign.synthetic@example.invalid", "student", ()),
            site=site, channel_id=channel, question_message_id=f"source-{job_id.hex}", source_revision=1,
        ) is None


def _outside_sources_decision(**override) -> NativeAnswerDecision:
    """M5.3: a library answer that displays no citation (here: no context)."""
    values = dict(
        outcome="outside_sources", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="no_context",
        prompt_version="raven-native-library-answer-v5", answer_sentence_count=1,
    )
    return NativeAnswerDecision(**(values | override))


@pytest.mark.non_rag_mariadb
def test_outside_sources_answer_persists_under_the_generation_fence_and_replays_idempotently(
    migrated_native_schema,
) -> None:
    """``outside_sources`` is a model answer: ``answer_reason`` stays ``model``."""
    from scr.DB.crud.jobs import JobConflict
    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = "What is the first-line treatment?"
    content = (
        "Note: This answer is not from the selected sources; it comes from general medical knowledge. "
        "Check it against your course references.\n\nA synthetic general answer."
    )
    decision = _outside_sources_decision()
    site, channel = "synthetic-outside.test", f"thread-{job_id.hex}"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
            question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None
        # The model-free path refuses it: the answer was generated.
        with pytest.raises(ValueError, match="no-context native answer requires a canonical decision"):
            repository.persist_native_no_context_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=access, content=content,
                answer_decision=decision,
            )
        repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access, content=content,
            answer_reason="model", answer_decision=decision,
        )
        # A replay of the same fenced write (the job reopened under the same
        # fence) is idempotent; a different decision for the same content is not.
        stored = session.get(RagChatJob, job_id)
        stored.state, stored.lease_expires_at = "generating", utc_now() + timedelta(seconds=30)
        session.flush()
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access, content=content,
            answer_reason="model", answer_decision=decision,
        )
        stored.state, stored.lease_expires_at = "generating", utc_now() + timedelta(seconds=30)
        session.flush()
        with pytest.raises(JobConflict):
            repository.persist_native_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=access, content=content,
                answer_reason="model", answer_decision=_model_decision(),
            )
        session.rollback()

    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(
            access=access, job_id=job_id, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
            question=question, question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
        )
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None
        repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence)
        repository.persist_native_answer_if_fenced(
            job_id=job_id, lease_fence=claim.lease_fence, access=access, content=content,
            answer_decision=decision,
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(RagChatJob, job_id)
        assert (stored.state, stored.answer_reason, stored.answer_content) == ("answered", "model", content)
        status = RagChatJobRepository(session).get_owned_answer_job(
            access=access, site=site, channel_id=channel,
            question_message_id=f"source-{job_id.hex}", source_revision=1,
        )
        assert status is not None and status.answer_decision == decision


def test_outside_sources_decision_cannot_be_persisted_with_a_no_context_reason() -> None:
    """Refused before any database access, so this needs no schema."""
    repository = RagChatJobRepository(None)  # type: ignore[arg-type]
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    with pytest.raises(ValueError, match="no-context native answer requires a canonical decision"):
        repository.persist_native_answer_if_fenced(
            job_id=uuid4(), lease_fence=1, access=access, content="text",
            answer_reason="no_context", answer_decision=_outside_sources_decision(),
        )
    with pytest.raises(ValueError, match="no-context native answer requires a canonical decision"):
        repository.persist_native_no_context_answer_if_fenced(
            job_id=uuid4(), lease_fence=1, access=access, content="text",
            answer_decision=_outside_sources_decision(),
        )


@pytest.mark.parametrize("content", [
    "A synthetic general answer.",
    # Declared in front of nothing.
    "Note: This answer is not from the selected sources; it comes from general medical knowledge. "
    "Check it against your course references.\n\n   ",
    # The separator is part of the contract.
    "Note: This answer is not from the selected sources; it comes from general medical knowledge. "
    "Check it against your course references. A synthetic general answer.",
    # Declared twice.
    "Note: This answer is not from the selected sources; it comes from general medical knowledge. "
    "Check it against your course references.\n\nNote: This answer is not from the selected sources; "
    "it comes from general medical knowledge. Check it against your course references.\n\nAnswer.",
])
def test_an_outside_sources_answer_without_its_declaration_is_refused(content: str) -> None:
    """M5.3: the declaration is checked at persistence too, before any database access."""
    repository = RagChatJobRepository(None)  # type: ignore[arg-type]
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    with pytest.raises(ValueError, match="must open with its declaration"):
        repository.persist_native_answer_if_fenced(
            job_id=uuid4(), lease_fence=1, access=access, content=content,
            answer_reason="model", answer_decision=_outside_sources_decision(),
        )


# ---------------------------------------------------------------------------
# First-question fixes (2026-10-11): failure notices and the summary skip.
# ---------------------------------------------------------------------------


def _accept_and_fail(repository, *, access, job_id, now, failure_kind, site="synthetic-notice.test"):
    question = f"Synthetic question {job_id.hex}"
    repository.accept_native_answer_in_transaction(
        access=access, job_id=job_id, site=site, channel_id="thread-notice",
        question_message_id=f"source-{job_id.hex}", source_revision=0, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=100, owner_queue_limit=100,
    )
    claim = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
    assert claim is not None and claim.id == job_id
    repository.fail_pre_dispatch(job_id=job_id, lease_fence=claim.lease_fence, failure_kind=failure_kind, now=now)
    return claim


@pytest.mark.non_rag_mariadb
def test_failure_notice_claims_only_recent_noticeable_failures_and_is_fenced(migrated_native_schema) -> None:
    from scr.DB.crud.jobs import FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS, FAILURE_NOTICE_WINDOW_SECONDS, JobLeaseLost
    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    base = datetime.now() + timedelta(seconds=1)
    old_id, noticed_id = uuid4(), uuid4()
    excluded_ids = {kind: uuid4() for kind in sorted(FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS)}
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        # Failed long before the window: a new dispatcher must not post into it.
        _accept_and_fail(repository, access=access, job_id=old_id, now=base, failure_kind="library_context_unavailable")
        later = base + timedelta(seconds=FAILURE_NOTICE_WINDOW_SECONDS + 60)
        for offset, (kind, job_id) in enumerate(excluded_ids.items(), start=1):
            _accept_and_fail(repository, access=access, job_id=job_id, now=later + timedelta(seconds=offset), failure_kind=kind)
        failed_at = later + timedelta(seconds=10)
        _accept_and_fail(repository, access=access, job_id=noticed_id, now=failed_at, failure_kind="library_context_unavailable")
        now = failed_at + timedelta(seconds=1)

        claim = repository.claim_next_failure_notice(lease_seconds=30, now=now)
        assert claim is not None and claim.id == noticed_id
        assert (claim.state, claim.failure_kind) == ("failed", "library_context_unavailable")
        # A live notice lease is exclusive; nothing else is eligible.
        assert repository.claim_next_failure_notice(lease_seconds=30, now=now) is None
        repository.reschedule_failure_notice(job_id=noticed_id, lease_fence=claim.lease_fence, delay_seconds=10, now=now)
        assert repository.claim_next_failure_notice(lease_seconds=30, now=now + timedelta(seconds=5)) is None
        retry = repository.claim_next_failure_notice(lease_seconds=30, now=now + timedelta(seconds=11))
        assert retry is not None and retry.id == noticed_id and retry.lease_fence == claim.lease_fence + 1
        with pytest.raises(JobLeaseLost):
            repository.record_failure_notice_receipt(
                job_id=noticed_id, lease_fence=claim.lease_fence, raven_reply_message_id="reply-stale",
                now=now + timedelta(seconds=12),
            )
        repository.record_failure_notice_receipt(
            job_id=noticed_id, lease_fence=retry.lease_fence, raven_reply_message_id="reply-notice",
            now=now + timedelta(seconds=12),
        )
        assert repository.claim_next_failure_notice(lease_seconds=30, now=now + timedelta(seconds=13)) is None
        assert repository.failure_notice_reply_message_ids(
            access=access, site="synthetic-notice.test", channel_id="thread-notice",
        ) == frozenset({"reply-notice"})
        # The notice slot is terminal: a UI must not poll it for a decision.
        decision = repository.get_owned_native_answer_decision_for_reply(
            access=access, site="synthetic-notice.test", channel_id="thread-notice", raven_reply_message_id="reply-notice",
        )
        assert (decision.state, decision.answer_decision) == ("none", None)
        session.commit()

    with Session(migrated_native_schema) as session:
        job = session.get(RagChatJob, noticed_id)
        assert (job.state, job.failure_kind, job.raven_reply_message_id, job.lease_expires_at) == (
            "failed", "library_context_unavailable", "reply-notice", None,
        )
        for job_id in (old_id, *excluded_ids.values()):
            assert session.get(RagChatJob, job_id).raven_reply_message_id is None


@pytest.mark.non_rag_mariadb
def test_an_abandoned_failure_notice_is_never_claimed_again(migrated_native_schema) -> None:
    from scr.DB.crud.jobs import FAILURE_NOTICE_WINDOW_SECONDS

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    now = datetime.now() + timedelta(seconds=1)
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_and_fail(repository, access=access, job_id=job_id, now=now, failure_kind="pre_dispatch_retry_exhausted")
        claim = repository.claim_next_failure_notice(lease_seconds=30, now=now + timedelta(seconds=1))
        assert claim is not None and claim.id == job_id
        repository.abandon_failure_notice(job_id=job_id, lease_fence=claim.lease_fence, now=now + timedelta(seconds=1))
        for later in (2, FAILURE_NOTICE_WINDOW_SECONDS - 1, FAILURE_NOTICE_WINDOW_SECONDS + 1, 10 * FAILURE_NOTICE_WINDOW_SECONDS):
            assert repository.claim_next_failure_notice(lease_seconds=30, now=now + timedelta(seconds=later)) is None
        session.commit()


@pytest.mark.non_rag_mariadb
def test_a_summary_with_nothing_to_compact_completes_without_writing_state(migrated_native_schema) -> None:
    from scr.DB.crud.memory import ChatMemoryRepository
    from scr.DB.models import RagChatJob

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic-skip.test", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=access, state_id=uuid4(), site=site, channel_id=channel, enable_default_title=True,
        )
        first = repository.accept_or_coalesce_native_summary(
            access=access, job_id=uuid4(), site=site, channel_id=channel,
            question_message_id="question-1", source_revision=0, question="Synthetic question",
        )
        first_id = first.id
        now = datetime.now() + timedelta(seconds=1)
        claim = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
        assert claim is not None and claim.id == first_id
        # A newer delivered answer coalesces into the running intent: the skip
        # must hand the newer transcript back instead of resolving it.
        repository.accept_or_coalesce_native_summary(
            access=access, job_id=uuid4(), site=site, channel_id=channel,
            question_message_id="question-2", source_revision=0, question="Synthetic follow-up",
        )
        assert repository.skip_native_summary_if_fenced(
            job_id=first_id, lease_fence=claim.lease_fence, access=access,
            expected_coalesce_version=claim.summary_coalesce_version, now=now,
        ) is False
        again = repository.claim_next_generation(lease_seconds=30, now=now + timedelta(seconds=1), native_only=True)
        assert again is not None and again.id == first_id
        assert repository.skip_native_summary_if_fenced(
            job_id=first_id, lease_fence=again.lease_fence, access=access,
            expected_coalesce_version=again.summary_coalesce_version, now=now + timedelta(seconds=1),
        ) is True
        session.commit()

    with Session(migrated_native_schema) as session:
        job = session.get(RagChatJob, first_id)
        assert (job.state, job.generation_started_at) == ("delivered", None)
        state = ChatMemoryRepository(session).get_native_conversation_state(access=access, site=site, channel_id=channel)
        assert state is not None and state.summary is None and state.summary_watermark_message_id is None


# ---------------------------------------------------------------------------
# M13 F4: an operator resolves a stale ``uncertain`` answer
# ---------------------------------------------------------------------------


def _accept_in_thread(repository, *, access, job_id, site, channel_id):
    question = f"Synthetic question {job_id.hex}"
    repository.accept_native_answer_in_transaction(
        access=access, job_id=job_id, site=site, channel_id=channel_id,
        question_message_id=f"source-{job_id.hex}", source_revision=0, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=100, owner_queue_limit=100,
    )


def _make_uncertain(repository, *, job_id, now, failure_kind="invalid_model_answer"):
    claim = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
    assert claim is not None and claim.id == job_id
    repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence, now=now)
    repository.mark_ambiguous_failure(job_id=job_id, lease_fence=claim.lease_fence, failure_kind=failure_kind, now=now)
    return claim


@pytest.mark.non_rag_mariadb
def test_an_operator_resolves_only_a_stale_uncertain_answer_and_the_thread_moves_with_a_notice(
    migrated_native_schema,
) -> None:
    from scr.DB.crud.jobs import OPERATOR_UNCERTAIN_MIN_AGE_SECONDS, UncertainAnswerJob
    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now
    from scr.integrations.raven_job_contract import FAILURE_NOTICE_GENERAL, failure_notice_text

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic-operator.test", "thread-operator"
    stuck_id, waiting_id = uuid4(), uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_in_thread(repository, access=access, job_id=stuck_id, site=site, channel_id=channel)
        _accept_in_thread(repository, access=access, job_id=waiting_id, site=site, channel_id=channel)
        t0 = (utc_now() + timedelta(seconds=1)).replace(microsecond=0)
        claim = _make_uncertain(repository, job_id=stuck_id, now=t0)
        # No barrier: an uncertain answer never blocks the thread (the later
        # question is claimed below, after the operator step).
        listed = [row for row in repository.list_uncertain_answers() if row.job_id == stuck_id]
        assert len(listed) == 1 and isinstance(listed[0], UncertainAnswerJob)
        assert (listed[0].site, listed[0].channel_id, listed[0].failure_kind, listed[0].waiting_jobs) == (
            site, channel, "invalid_model_answer", 1,
        )
        assert listed[0].uncertain_since == t0.replace(tzinfo=UTC)
        assert waiting_id not in {row.job_id for row in repository.list_uncertain_answers()}

        # Too young (a worker may only just have written it): nothing changes.
        early = t0 + timedelta(seconds=OPERATOR_UNCERTAIN_MIN_AGE_SECONDS - 1)
        refused = repository.resolve_uncertain_answer_by_operator(job_id=stuck_id, now=early)
        assert (refused.outcome, refused.notice_due) == ("too_recent", False)
        # A longer floor is honoured; a shorter one is never accepted.
        assert repository.resolve_uncertain_answer_by_operator(
            job_id=stuck_id, min_age_seconds=3_600, now=t0 + timedelta(seconds=OPERATOR_UNCERTAIN_MIN_AGE_SECONDS),
        ).outcome == "too_recent"
        for bad in (0, OPERATOR_UNCERTAIN_MIN_AGE_SECONDS - 1, True, "600"):
            with pytest.raises(ValueError, match="min_age_seconds"):
                repository.resolve_uncertain_answer_by_operator(job_id=stuck_id, min_age_seconds=bad, now=early)
        assert session.get(RagChatJob, stuck_id).state == "uncertain"
        assert repository.resolve_uncertain_answer_by_operator(job_id=uuid4(), now=early).outcome == "not_found"

        resolved_at = t0 + timedelta(seconds=OPERATOR_UNCERTAIN_MIN_AGE_SECONDS)
        resolved = repository.resolve_uncertain_answer_by_operator(job_id=stuck_id, now=resolved_at)
        assert (resolved.outcome, resolved.failure_kind, resolved.notice_due) == ("resolved", "invalid_model_answer", True)
        assert repository.resolve_uncertain_answer_by_operator(
            job_id=stuck_id, now=resolved_at + timedelta(seconds=1),
        ).outcome == "not_uncertain"
        assert stuck_id not in {row.job_id for row in repository.list_uncertain_answers()}

        # The dispatcher's existing notice claim takes it, with the general
        # Arabic notice, and the next question of the thread is claimed.
        notice = repository.claim_next_failure_notice(lease_seconds=30, now=resolved_at + timedelta(seconds=1))
        assert notice is not None and notice.id == stuck_id and notice.lease_fence == claim.lease_fence + 2
        assert failure_notice_text(notice.failure_kind) == FAILURE_NOTICE_GENERAL
        following = repository.claim_next_generation(
            lease_seconds=30, now=resolved_at + timedelta(seconds=1), native_only=True,
        )
        assert following is not None and following.id == waiting_id
        session.commit()

    with Session(migrated_native_schema) as session:
        job = session.get(RagChatJob, stuck_id)
        assert (job.state, job.failure_kind, job.completed_at, job.available_at, job.answer_content) == (
            "failed", "invalid_model_answer", resolved_at, resolved_at, None,
        )


@pytest.mark.non_rag_mariadb
def test_an_uncertain_answer_with_intact_durable_text_is_released_for_delivery(migrated_native_schema) -> None:
    """No worker ever leases an ``uncertain`` job, so the persisted-answer
    reconciler never runs for it: the operator's transition delivers it."""

    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic-operator.test", f"thread-{uuid4().hex}"
    job_id, waiting_id = uuid4(), uuid4()
    answer = "Synthetic durable answer"
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_in_thread(repository, access=access, job_id=job_id, site=site, channel_id=channel)
        _accept_in_thread(repository, access=access, job_id=waiting_id, site=site, channel_id=channel)
        t0 = (utc_now() + timedelta(seconds=1)).replace(microsecond=0)
        claim = _make_uncertain(repository, job_id=job_id, now=t0, failure_kind="generation_lease_expired")
        row = session.get(RagChatJob, job_id)
        row.answer_content = answer
        row.answer_content_digest = sha256(answer.encode()).hexdigest()
        row.updated_at = t0
        session.flush()
        # The age floor holds here too.
        assert repository.resolve_uncertain_answer_by_operator(
            job_id=job_id, now=t0 + timedelta(seconds=599),
        ).outcome == "too_recent"
        later = t0 + timedelta(days=1)
        result = repository.resolve_uncertain_answer_by_operator(job_id=job_id, now=later)
        assert (result.outcome, result.failure_kind, result.notice_due) == (
            "answer_recovered", "generation_lease_expired", False,
        )
        job = session.get(RagChatJob, job_id)
        assert (job.state, job.failure_kind, job.lease_expires_at, job.completed_at, job.lease_fence) == (
            "answered", None, None, None, claim.lease_fence + 1,
        )
        # Never a failure notice; the delivery claim takes the same text.
        assert repository.claim_next_failure_notice(lease_seconds=30, now=later) is None
        delivery = repository.claim_next_delivery(lease_seconds=30, now=later, native_only=True)
        assert delivery is not None and delivery.id == job_id
        assert repository.load_native_answer_for_delivery(job_id=job_id, lease_fence=delivery.lease_fence) == answer
        # The thread still waits for the callback-confirmed receipt, as usual.
        assert repository.claim_next_generation(lease_seconds=30, now=later, native_only=True) is None
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_an_uncertain_answer_with_a_broken_digest_is_failed_not_delivered(migrated_native_schema) -> None:
    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_in_thread(repository, access=access, job_id=job_id, site="synthetic-operator.test",
                          channel_id=f"thread-{job_id.hex}")
        t0 = utc_now() + timedelta(seconds=1)
        _make_uncertain(repository, job_id=job_id, now=t0)
        row = session.get(RagChatJob, job_id)
        row.answer_content = "Synthetic durable answer"
        row.answer_content_digest = "0" * 64
        row.updated_at = t0
        session.flush()
        later = t0 + timedelta(days=1)
        result = repository.resolve_uncertain_answer_by_operator(job_id=job_id, now=later)
        assert (result.outcome, result.notice_due) == ("resolved", True)
        assert session.get(RagChatJob, job_id).state == "failed"
        assert repository.claim_next_delivery(lease_seconds=30, now=later, native_only=True) is None
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_an_operator_resolves_a_quarantined_expired_generation_and_the_old_fence_is_dead(
    migrated_native_schema,
) -> None:
    """The second way into ``uncertain``: a worker's generation lease ran out
    while it may still hold the old fence.  After the resolve, nothing that
    worker sends can persist an answer or move the job again."""

    from scr.DB.crud.jobs import JobLeaseLost
    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_in_thread(repository, access=access, job_id=job_id, site="synthetic-operator.test",
                          channel_id=f"thread-{job_id.hex}")
        t0 = (utc_now() + timedelta(seconds=1)).replace(microsecond=0)
        claim = repository.claim_next_generation(lease_seconds=30, now=t0, native_only=True)
        assert claim is not None and claim.id == job_id
        repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence, now=t0)
        expired = t0 + timedelta(seconds=60)
        assert repository.quarantine_expired_generations(now=expired) >= 1
        job = session.get(RagChatJob, job_id)
        assert (job.state, job.failure_kind) == ("uncertain", "generation_lease_expired")
        assert job_id in {row.job_id for row in repository.list_uncertain_answers()}

        resolved_at = expired + timedelta(minutes=10)
        result = repository.resolve_uncertain_answer_by_operator(job_id=job_id, now=resolved_at)
        assert (result.outcome, result.failure_kind, result.notice_due) == (
            "resolved", "generation_lease_expired", True,
        )
        with pytest.raises(JobLeaseLost):
            repository.persist_native_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=access,
                content="Synthetic late answer", answer_decision=_model_decision(),
            )
        with pytest.raises(JobLeaseLost):
            repository.mark_ambiguous_failure(
                job_id=job_id, lease_fence=claim.lease_fence, failure_kind="invalid_model_answer",
                now=resolved_at,
            )
        job = session.get(RagChatJob, job_id)
        assert (job.state, job.failure_kind, job.answer_content) == ("failed", "generation_lease_expired", None)
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_a_resolved_answer_with_a_bound_reply_owes_no_notice(migrated_native_schema) -> None:
    from scr.DB.models import RagChatJob
    from scr.DB.models.base import utc_now

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        _accept_in_thread(repository, access=access, job_id=job_id, site="synthetic-operator.test",
                          channel_id=f"thread-{job_id.hex}")
        t0 = utc_now() + timedelta(seconds=1)
        _make_uncertain(repository, job_id=job_id, now=t0)
        session.get(RagChatJob, job_id).raven_reply_message_id = f"reply-{job_id.hex}"
        session.flush()
        later = t0 + timedelta(minutes=11)
        result = repository.resolve_uncertain_answer_by_operator(job_id=job_id, now=later)
        assert (result.outcome, result.notice_due) == ("resolved", False)
        assert repository.claim_next_failure_notice(lease_seconds=30, now=later) is None
        session.rollback()


def _accept_waiting_answer(session, *, label: str):
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    job_id = uuid4()
    question = f"Synthetic queue-wait question {label}"
    RagChatJobRepository(session).accept_native_answer_in_transaction(
        access=access, job_id=job_id, site=f"synthetic-{label}.test", channel_id=f"thread-{job_id.hex}",
        question_message_id=f"question-{job_id.hex}", source_revision=1,
        question=question, question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=None, global_queue_limit=10_000, owner_queue_limit=10_000,
    )
    return job_id


def _claim_job(repository, job_id, *, now):
    """Claim until ``job_id`` comes up (the disposable schema is shared)."""
    for _ in range(50):
        claimed = repository.claim_next_generation(lease_seconds=30, now=now, native_only=True)
        assert claimed is not None
        if claimed.id == job_id:
            return claimed
    raise AssertionError("the job was never claimed")


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("kind", ["model_cold_start", "model_capacity"])
def test_a_model_wait_kind_survives_the_next_claim_and_clears_once_the_job_runs(migrated_native_schema, kind) -> None:
    """The durable "has this job waited" proof (2026-11-01): no restart or second dispatcher loses it."""
    from scr.DB.crud.jobs import MODEL_WAIT_FAILURE_KINDS, PreDispatchRescheduleResult
    from scr.DB.models import RagChatJob

    assert kind in MODEL_WAIT_FAILURE_KINDS
    t0 = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3650)
    with Session(migrated_native_schema) as session:
        job_id = _accept_waiting_answer(session, label=kind.replace("_", "-"))
        session.commit()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        first = _claim_job(repository, job_id, now=t0)
        assert first.failure_kind is None
        assert repository.reschedule_pre_dispatch(
            job_id=job_id, lease_fence=first.lease_fence, delay_seconds=5, failure_kind=kind,
            counts_as_provider_rejection=False, max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=900, now=t0,
        ) is PreDispatchRescheduleResult.REQUEUED
        session.commit()
    # A fresh session: a restarted or second dispatcher.
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        again = _claim_job(repository, job_id, now=t0 + timedelta(seconds=10))
        assert again.failure_kind == kind
        assert again.pre_dispatch_retry_count == 0
        repository.mark_generation_started(job_id=job_id, lease_fence=again.lease_fence, now=t0 + timedelta(seconds=11))
        session.commit()
        assert session.get(RagChatJob, job_id).failure_kind is None


@pytest.mark.non_rag_mariadb
def test_any_other_kind_is_still_cleared_by_the_next_claim(migrated_native_schema) -> None:
    from scr.DB.crud.jobs import PreDispatchRescheduleResult

    t0 = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3651)
    with Session(migrated_native_schema) as session:
        job_id = _accept_waiting_answer(session, label="other-kind")
        session.commit()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        first = _claim_job(repository, job_id, now=t0)
        assert repository.reschedule_pre_dispatch(
            job_id=job_id, lease_fence=first.lease_fence, delay_seconds=1, failure_kind="channel_busy",
            counts_as_provider_rejection=False, max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=900, now=t0,
        ) is PreDispatchRescheduleResult.REQUEUED
        session.commit()
    with Session(migrated_native_schema) as session:
        assert _claim_job(RagChatJobRepository(session), job_id, now=t0 + timedelta(seconds=5)).failure_kind is None


@pytest.mark.non_rag_mariadb
def test_a_second_dispatcher_keeps_the_waited_before_guarantee_from_the_durable_row(migrated_native_schema) -> None:
    """Restart/second dispatcher: the claimed row alone makes a fresh process demand a verified ready."""
    import asyncio
    from types import SimpleNamespace

    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.integrations.answer_queue_wait import AnswerQueueWaitSettings
    from scr.integrations.raven_job_service import RavenJobDispatcher, RavenJobRuntimeSettings

    t0 = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3652)
    with Session(migrated_native_schema) as session:
        job_id = _accept_waiting_answer(session, label="second-dispatcher")
        session.commit()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        first = _claim_job(repository, job_id, now=t0)
        repository.reschedule_pre_dispatch(
            job_id=job_id, lease_fence=first.lease_fence, delay_seconds=5, failure_kind="model_cold_start",
            counts_as_provider_rejection=False, max_provider_rejections=3,
            max_pre_dispatch_elapsed_seconds=900, now=t0,
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        claimed = _claim_job(RagChatJobRepository(session), job_id, now=t0 + timedelta(seconds=10))
        session.commit()

    class Readiness:
        asked: list[bool] = []

        async def state(self, *, require_verified: bool = False) -> str:
            self.asked.append(require_verified)
            # An unproven 200: ready to a plain caller, starting to one that waited.
            return "starting" if require_verified else "ready"

    readiness = Readiness()
    fresh = RavenJobDispatcher(
        session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=RavenJobRuntimeSettings(queue_wait=AnswerQueueWaitSettings()),
        native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=lambda _job: None,
        native_only=True, model_readiness=readiness,
    )
    calls: list[str] = []

    async def repo_call(method: str, **_kwargs):
        calls.append(method)
        return PreDispatchRescheduleResult.REQUEUED

    fresh._repo_call = repo_call  # type: ignore[method-assign]
    fresh._schedule_job_preview = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    assert asyncio.run(fresh._defer_for_cold_model(claimed)) is True
    assert readiness.asked == [True]
    assert calls == ["reschedule_pre_dispatch"]


@pytest.mark.non_rag_mariadb
def test_incomplete_answer_replies_are_found_in_the_channel_only(migrated_native_schema) -> None:
    """Plan 2026-11-08 A4: an answer stored incomplete never re-enters a prompt (148bf2a7)."""

    import dataclasses

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic-incomplete.test", f"thread-{uuid4().hex}"
    decisions = {
        "reply-incomplete": dataclasses.replace(_model_decision(), answer_incomplete=True, regeneration_reason="incomplete"),
        "reply-complete": dataclasses.replace(_model_decision(), answer_incomplete=False),
        "reply-unchecked": _model_decision(),
    }
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        for index, (reply_id, decision) in enumerate(decisions.items()):
            job_id = uuid4()
            question = f"synthetic question {index}"
            repository.accept_native_answer_in_transaction(
                access=access, job_id=job_id, site=site, channel_id=channel,
                question_message_id=f"source-{job_id.hex}", source_revision=1,
                question=question, question_digest=sha256(question.encode()).hexdigest(),
                raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100,
            )
            claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
            assert claim is not None and claim.id == job_id
            repository.mark_generation_started(job_id=job_id, lease_fence=claim.lease_fence)
            repository.persist_native_answer_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, access=access,
                content="The layers of the cornea that can regenerate are", answer_decision=decision,
            )
            delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
            assert delivery is not None and delivery.id == job_id
            repository.record_native_delivery_receipt(
                job_id=job_id, lease_fence=delivery.lease_fence, actual_raven_reply_message_id=reply_id,
            )
            session.flush()
        session.commit()
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        assert repository.incomplete_answer_reply_message_ids(
            access=access, site=site, channel_id=channel,
        ) == frozenset({"reply-incomplete"})
        assert repository.incomplete_answer_reply_message_ids(
            access=access, site=site, channel_id="another-thread",
        ) == frozenset()
        assert repository.incomplete_answer_reply_message_ids(
            access=StudentAccessContext("foreign.synthetic@example.invalid", "student", ()),
            site=site, channel_id=channel,
        ) == frozenset()
        # Bounded to the newest answers: the incomplete one is the oldest.
        assert repository.incomplete_answer_reply_message_ids(
            access=access, site=site, channel_id=channel, limit=2,
        ) == frozenset()
        with pytest.raises(ValueError):
            repository.incomplete_answer_reply_message_ids(access=access, site=site, channel_id=channel, limit=0)
    # Capacity review 2026-11-09 (D1): the store's one-session lookup is the same union.
    from sqlalchemy.orm import sessionmaker

    from scr.DB.crud.jobs import RagChatJobNativeStore

    store = RagChatJobNativeStore(sessionmaker(bind=migrated_native_schema))
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        expected = (
            repository.failure_notice_reply_message_ids(access=access, site=site, channel_id=channel)
            | repository.assistant_turn_message_ids(access=access, site=site, channel_id=channel)
            | repository.incomplete_answer_reply_message_ids(access=access, site=site, channel_id=channel, limit=20)
        )
    combined = store.history_excluded_reply_message_ids(
        access=access, site=site, channel_id=channel, incomplete_limit=20,
    )
    assert combined == expected and "reply-incomplete" in combined


def test_summary_completion_locks_conversation_before_job(monkeypatch):
    from types import SimpleNamespace
    from scr.DB.crud import jobs
    calls = []
    access = StudentAccessContext('synthetic.student@example.invalid', 'student', ())
    job = SimpleNamespace(kind='summary', chat_id=None, owner_user_id=access.user_id,
                          site='synthetic.test', channel_id='thread', summary_coalesce_version=0)
    class Session:
        def execute(self, statement):
            calls.append('job_lookup')
            return SimpleNamespace(one_or_none=lambda: job)
        def scalar(self, statement):
            calls.append('state_lock' if statement._for_update_arg is not None else 'job_lookup')
            return object()
    repo = jobs.RagChatJobRepository(Session())
    def locked(**kwargs):
        calls.append('job_lock')
        return job
    monkeypatch.setattr(repo, '_active_lease', locked)
    monkeypatch.setattr(jobs.ChatMemoryRepository, 'compare_and_set_native_summary', lambda *args, **kwargs: True)
    monkeypatch.setattr(repo, '_complete_auxiliary', lambda *args: None)
    assert repo.complete_native_summary_if_fenced(
        job_id=uuid4(), lease_fence=1, access=access, expected_coalesce_version=0,
        expected_version=0, expected_watermark_message_id=None, summary='summary',
        summary_token_count=1, watermark_message_id='reply',
    )
    assert calls == ['job_lookup', 'state_lock', 'job_lock']


@pytest.mark.non_rag_mariadb
def test_summary_coalescing_claims_latest_frontier_without_changing_job_identity(migrated_native_schema):
    from scr.DB.crud.memory import ChatMemoryRepository
    access = StudentAccessContext('synthetic.student@example.invalid', 'student', ())
    site, channel = 'synthetic-frontier.test', f'thread-{uuid4().hex}'
    with Session(migrated_native_schema) as session:
        repo = RagChatJobRepository(session)
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=access, state_id=uuid4(), site=site, channel_id=channel, enable_default_title=True,
        )
        original = repo.accept_or_coalesce_native_summary(
            access=access, job_id=uuid4(), site=site, channel_id=channel,
            question_message_id='old', source_revision=1, question='old question',
        )
        repo.accept_or_coalesce_native_summary(
            access=access, job_id=uuid4(), site=site, channel_id=channel,
            question_message_id='new', source_revision=2, question='new question',
        )
        session.flush()
        claimed = repo.claim_next_generation(lease_seconds=30, native_only=True)
        assert claimed.id == original.id
        assert (claimed.question_message_id, claimed.source_revision, claimed.question) == ('new', 2, 'new question')
        assert (original.question_message_id, original.source_revision) == ('old', 1)
        session.rollback()


def test_summary_save_retries_only_its_transaction_on_deadlock(monkeypatch):
    from contextlib import nullcontext
    from scr.DB.crud import jobs
    calls = []
    class Session:
        def __enter__(self):
            calls.append('session')
            return self
        def __exit__(self, *args):
            return False
        def begin(self):
            return nullcontext()
    def complete(self, **kwargs):
        calls.append('save')
        if calls.count('save') == 1:
            raise RuntimeError(1213, 'synthetic deadlock')
        return True
    monkeypatch.setattr(jobs.RagChatJobRepository, 'complete_native_summary_if_fenced', complete)
    monkeypatch.setattr(jobs.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(jobs, 'RagChatJobAcceptanceCoordinator', lambda _factory: None)
    assert jobs.RagChatJobNativeStore(lambda: Session()).complete_native_summary_if_fenced()
    assert calls == ['session', 'save', 'session', 'save']
