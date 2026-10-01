"""Native ModelRun repository writers against guarded disposable MariaDB.

The provider values below are synthetic fixture values.  They prove repository
persistence and NULL handling, not a provider call or provider verification.
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.analytics import AnalyticsRepository
from scr.DB.models import ModelRun
from scr.DB.schemas.analytics import ModelRunFinish, ModelRunStart
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext


def _native_reference(owner: str) -> RavenMessageRef:
    return RavenMessageRef(
        owner_user_id=owner,
        site="synthetic.test",
        channel_id=f"thread-{uuid4().hex}",
        message_id=f"source-{uuid4().hex}",
    )


@pytest.mark.non_rag_mariadb
def test_native_model_run_start_and_finish_commit_all_supplied_provider_metadata(
    migrated_native_schema,
) -> None:
    """Start commits before the simulated network gap; finish uses a new session."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = _native_reference(access.user_id)
    run_id = uuid4()
    logical_request_id = str(uuid4())

    with Session(migrated_native_schema) as session:
        AnalyticsRepository(session).start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id,
                native_ref=reference,
                native_source_revision=1,
                invocation_kind="answer",
                provider="synthetic-provider",
                configured_model="synthetic-model",
                logical_request_id=logical_request_id,
                prompt_version="synthetic-prompt-v1",
                prompt_messages=[{"role": "user", "content": "synthetic question"}],
                request_parameters={"model": "synthetic-model", "max_tokens": 8},
            ),
        )
        session.commit()

    completed_at = datetime.now(UTC)
    with Session(migrated_native_schema) as session:
        AnalyticsRepository(session).finish_model_run(
            owner=access,
            run_id=run_id,
            native_ref=reference,
            native_source_revision=1,
            payload=ModelRunFinish(
                outcome="succeeded",
                gateway_request_id="synthetic-gateway-request",
                upstream_http_status=200,
                returned_model="synthetic-returned-model",
                completed_at=completed_at,
                latency_ms=9,
                input_tokens=2,
                output_tokens=3,
                total_tokens=5,
                cached_tokens=0,
                usage_source="upstream_reported",
                finish_reason="stop",
            ),
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(ModelRun, run_id)
        assert stored is not None
        assert (
            stored.chat_id,
            stored.raven_owner_user_id,
            stored.raven_site,
            stored.raven_channel_id,
            stored.raven_triggering_message_id,
            stored.raven_source_revision,
            stored.raven_answer_message_id,
        ) == (
            None,
            access.user_id,
            reference.site,
            reference.channel_id,
            reference.message_id,
            1,
            None,
        )
        assert stored.raven_provenance_key and len(stored.raven_provenance_key) == 64
        assert (
            stored.logical_request_id,
            stored.gateway_request_id,
            stored.invocation_kind,
            stored.outcome,
            stored.upstream_http_status,
            stored.failure_kind,
            stored.provider,
            stored.configured_model,
            stored.returned_model,
            stored.prompt_version,
        ) == (
            logical_request_id,
            "synthetic-gateway-request",
            "answer",
            "succeeded",
            200,
            None,
            "synthetic-provider",
            "synthetic-model",
            "synthetic-returned-model",
            "synthetic-prompt-v1",
        )
        assert stored.prompt_messages == [{"role": "user", "content": "synthetic question"}]
        assert stored.request_parameters == {"model": "synthetic-model", "max_tokens": 8, "temperature": None}
        assert stored.input_attachment is None
        assert stored.started_at is not None
        # MariaDB DATETIME has no timezone payload; the repository normalized
        # the UTC instant before persistence and the dialect returns it naive.
        assert stored.completed_at == completed_at.replace(tzinfo=None)
        assert stored.started_at <= stored.completed_at
        assert (
            stored.latency_ms,
            stored.input_tokens,
            stored.output_tokens,
            stored.total_tokens,
            stored.cached_tokens,
            stored.usage_source,
            stored.finish_reason,
        ) == (9, 2, 3, 5, 0, "upstream_reported", "stop")


@pytest.mark.non_rag_mariadb
def test_native_model_run_failed_without_usage_keeps_unknown_fields_null(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    reference = _native_reference(access.user_id)
    run_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = AnalyticsRepository(session)
        repository.start_model_run(
            owner=access,
            payload=ModelRunStart(
                run_id=run_id, native_ref=reference, native_source_revision=0,
                invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
            ),
        )
        repository.finish_model_run(
            owner=access, run_id=run_id, native_ref=reference, native_source_revision=0,
            payload=ModelRunFinish(outcome="failed", failure_kind="known_rejection"),
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        stored = session.get(ModelRun, run_id)
        assert stored is not None
        assert stored.outcome == "failed"
        assert stored.failure_kind == "known_rejection"
        assert stored.completed_at is not None
        assert (
            stored.gateway_request_id, stored.upstream_http_status, stored.returned_model,
            stored.latency_ms, stored.input_tokens, stored.output_tokens, stored.total_tokens,
            stored.cached_tokens, stored.usage_source, stored.finish_reason,
        ) == (None, None, None, None, None, None, None, None, None, None)

@pytest.mark.non_rag_mariadb
def test_native_head_aggregate_summary_does_not_query_retired_projection_tables(migrated_native_schema) -> None:
    """The current native head has no chats/messages tables to join."""
    from datetime import timedelta

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    now = datetime.now(UTC)
    with Session(migrated_native_schema) as session:
        summary = AnalyticsRepository(session).aggregate_summary(
            owner=access,
            start_at=now - timedelta(minutes=1),
            end_at=now + timedelta(minutes=1),
        )
    assert summary.legacy_question_count == 0
    assert summary.question_count == summary.native_accepted_question_count
    assert isinstance(summary.model_run_count, int)
    assert isinstance(summary.total_tokens, (int, type(None)))

@pytest.mark.non_rag_mariadb
def test_native_per_conversation_aggregate_uses_site_and_channel_not_retired_chat_uuid(migrated_native_schema) -> None:
    from hashlib import sha256

    from scr.DB.crud.jobs import RagChatJobRepository
    from scr.DB.crud.native_analytics import NativeAnalyticsRepository
    from scr.DB.schemas.native_analytics import NativeChatEventCreate
    from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    channel = f"thread-{uuid4().hex}"
    source = f"source-{uuid4().hex}"
    question = "native aggregate question"
    job_id, run_id = uuid4(), uuid4()
    with Session(migrated_native_schema) as session:
        RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access, job_id=job_id, site="synthetic.test", channel_id=channel,
            question_message_id=source, source_revision=1, question=question,
            question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
            global_queue_limit=100, owner_queue_limit=100,
        )
        reference = RavenMessageRef(owner_user_id=access.user_id, site="synthetic.test", channel_id=channel, message_id=source)
        repository = AnalyticsRepository(session)
        repository.start_model_run(owner=access, payload=ModelRunStart(
            run_id=run_id, native_ref=reference, native_source_revision=1,
            invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
        ))
        repository.finish_model_run(
            owner=access, run_id=run_id, native_ref=reference, native_source_revision=1,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=6, total_tokens=4, usage_source="upstream_reported"),
        )
        NativeAnalyticsRepository(session).record_event(
            reference=RavenConversationRef(owner_user_id=access.user_id, site="synthetic.test", channel_id=channel),
            payload=NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open"),
        )
        session.commit()

    now = datetime.now(UTC)
    with Session(migrated_native_schema) as session:
        rows = AnalyticsRepository(session).aggregate_owned_chat_metrics(
            owner=access, start_at=now.replace(year=now.year - 1), end_at=now, limit=100
        )
    row = next(item for item in rows if item.raven_channel_id == channel)
    assert (
        row.source, row.chat_id, row.raven_site, row.raven_channel_id,
        row.question_count, row.legacy_question_count, row.native_accepted_question_count,
        row.model_run_count, row.total_tokens,
    ) == ("native", None, "synthetic.test", channel, 1, 0, 1, 1, 4)


@pytest.mark.non_rag_mariadb
def test_native_aggregates_are_owner_scoped_across_distinct_verified_channels(migrated_native_schema) -> None:
    """An owner report cannot include another owner's native conversation metrics."""

    from datetime import timedelta
    from hashlib import sha256

    from scr.DB.crud.jobs import RagChatJobRepository
    from scr.DB.crud.native_analytics import NativeAnalyticsRepository
    from scr.DB.schemas.native_analytics import NativeChatEventCreate
    from scr.DB.schemas.raven_provenance import RavenConversationRef

    first = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    second_user = f"synthetic.aggregate.{uuid4().hex}@example.invalid"
    second = StudentAccessContext(second_user, "student", ())
    site = "synthetic.test"
    channels = (f"thread-owner-first-{uuid4().hex}", f"thread-owner-second-{uuid4().hex}")
    window_start = datetime.now(UTC) - timedelta(minutes=5)
    window_end = datetime.now(UTC) + timedelta(minutes=5)

    from sqlalchemy import text

    try:
        with Session(migrated_native_schema) as session:
            # The guarded fixture deliberately seeds only its default test user.
            # This marker-bound ERP parent exists only for this owner-isolation
            # proof and is explicitly removed below.
            session.execute(text("INSERT INTO tabUser (name) VALUES (:name)"), {"name": second.user_id})
            for index, (access, token_count, usage_source) in enumerate(
                ((first, 5, "upstream_reported"), (second, None, None)), start=1
            ):
                channel = channels[index - 1]
                question = f"Synthetic owner {index} question"
                source = f"source-owner-{index}-{uuid4().hex}"
                reference = RavenMessageRef(
                    owner_user_id=access.user_id, site=site, channel_id=channel, message_id=source
                )
                RagChatJobRepository(session).accept_native_answer_in_transaction(
                    access=access, job_id=uuid4(), site=site, channel_id=channel,
                    question_message_id=source, source_revision=1, question=question,
                    question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
                    global_queue_limit=100, owner_queue_limit=100,
                )
                run_id = uuid4()
                analytics = AnalyticsRepository(session)
                analytics.start_model_run(owner=access, payload=ModelRunStart(
                    run_id=run_id, native_ref=reference, native_source_revision=1,
                    invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
                ))
                finish_kwargs = {"outcome": "succeeded", "latency_ms": index}
                if usage_source is not None:
                    finish_kwargs.update(
                        input_tokens=2, output_tokens=3, total_tokens=token_count, usage_source=usage_source
                    )
                analytics.finish_model_run(
                    owner=access, run_id=run_id, native_ref=reference, native_source_revision=1,
                    payload=ModelRunFinish(**finish_kwargs),
                )
                NativeAnalyticsRepository(session).record_event(
                    reference=RavenConversationRef(
                        owner_user_id=access.user_id, site=site, channel_id=channel
                    ),
                    payload=NativeChatEventCreate(event_id=uuid4(), ui_session_id=uuid4(), event_type="open"),
                )
            session.commit()

        with Session(migrated_native_schema) as session:
            analytics = AnalyticsRepository(session)
            first_summary = analytics.aggregate_summary(owner=first, start_at=window_start, end_at=window_end)
            second_summary = analytics.aggregate_summary(owner=second, start_at=window_start, end_at=window_end)
            first_rows = analytics.aggregate_owned_chat_metrics(
                owner=first, start_at=window_start, end_at=window_end, limit=10
            )
            second_rows = analytics.aggregate_owned_chat_metrics(
                owner=second, start_at=window_start, end_at=window_end, limit=10
            )
            first_buckets = analytics.aggregate_owned_activity_buckets(
                owner=first, start_at=window_start, end_at=window_end, limit=10
            )
            second_buckets = analytics.aggregate_owned_activity_buckets(
                owner=second, start_at=window_start, end_at=window_end, limit=10
            )

        assert (
            first_summary.event_count, first_summary.question_count, first_summary.model_run_count,
            first_summary.total_tokens, first_summary.known_usage_run_count, first_summary.unknown_usage_run_count,
        ) == (1, 1, 1, 5, 1, 0)
        assert (
            second_summary.event_count, second_summary.question_count, second_summary.model_run_count,
            second_summary.total_tokens, second_summary.known_usage_run_count, second_summary.unknown_usage_run_count,
        ) == (1, 1, 1, None, 0, 1)
        assert [(row.raven_site, row.raven_channel_id, row.question_count, row.model_run_count, row.total_tokens) for row in first_rows] == [
            (site, channels[0], 1, 1, 5)
        ]
        assert [(row.raven_site, row.raven_channel_id, row.question_count, row.model_run_count, row.total_tokens) for row in second_rows] == [
            (site, channels[1], 1, 1, None)
        ]
        assert sum(bucket.event_count for bucket in first_buckets) == 1
        assert sum(bucket.event_count for bucket in second_buckets) == 1
    finally:
        # This is the exact temporary ERP parent created above. Its FK cascade
        # removes only this test's second-owner rows before the shared fixture
        # performs its retained-table reset.
        with migrated_native_schema.begin() as connection:
            connection.execute(text("DELETE FROM tabUser WHERE name = :name"), {"name": second.user_id})
