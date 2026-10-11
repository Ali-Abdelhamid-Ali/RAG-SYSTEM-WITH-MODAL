"""Native analytics report aggregates against guarded disposable MariaDB.

The rows are written by their owners' writers -- ``ModelRunRepository``
(``answering``) and ``NativeConversationActivityRepository`` (``conversation``)
-- and read back by ``AnalyticsRepository`` through ``answering``'s read model.
The model-run writer tests moved to ``test_model_runs.py`` on 2026-10-11.
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.analytics import AnalyticsRepository
from scr.DB.crud.model_runs import ModelRunRepository
from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext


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
    from scr.DB.crud.conversation_activity import NativeConversationActivityRepository
    from scr.DB.schemas.conversation_activity import NativeChatEventCreate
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
        repository = ModelRunRepository(session)
        repository.start_model_run(owner=access, payload=ModelRunStart(
            run_id=run_id, native_ref=reference, native_source_revision=1,
            invocation_kind="answer", provider="synthetic-provider", configured_model="synthetic-model",
        ))
        repository.finish_model_run(
            owner=access, run_id=run_id, native_ref=reference, native_source_revision=1,
            payload=ModelRunFinish(outcome="succeeded", latency_ms=6, total_tokens=4, usage_source="upstream_reported"),
        )
        NativeConversationActivityRepository(session).record_event(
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
    from scr.DB.crud.conversation_activity import NativeConversationActivityRepository
    from scr.DB.schemas.conversation_activity import NativeChatEventCreate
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
                analytics = ModelRunRepository(session)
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
                NativeConversationActivityRepository(session).record_event(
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
            # The live activity report reads event buckets through
            # ``aggregate_activity_peaks``; each owner must see only its own
            # single event and session.
            first_buckets = analytics.aggregate_activity_peaks(
                owner=first, start_at=window_start, end_at=window_end, granularity="hour", limit=10
            )
            second_buckets = analytics.aggregate_activity_peaks(
                owner=second, start_at=window_start, end_at=window_end, granularity="hour", limit=10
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
        assert sum(bucket.active_sessions for bucket in first_buckets) == 1
        assert sum(bucket.active_sessions for bucket in second_buckets) == 1
    finally:
        # This is the exact temporary ERP parent created above. Its FK cascade
        # removes only this test's second-owner rows before the shared fixture
        # performs its retained-table reset.
        with migrated_native_schema.begin() as connection:
            connection.execute(text("DELETE FROM tabUser WHERE name = :name"), {"name": second.user_id})
