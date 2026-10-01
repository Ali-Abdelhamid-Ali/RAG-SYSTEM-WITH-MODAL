from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.integrations.api_contracts import (
    AnalyticsChatEventsResponse,
    AnalyticsChatMetricsResponse,
    AnalyticsLatencyResponse,
    AnalyticsModelRunsResponse,
    AnalyticsPeakHourResponse,
    AnalyticsQuestionScopeResponse,
    AnalyticsRunOutcomesResponse,
    AnalyticsSummaryResponse,
    AnalyticsUsageResponse,
    AnalyticsWindowResponse,
    ChatHeaderResponse,
    ChatMessageResponse,
    MemoryFactCreatePayload,
    NativeConversationReferenceResponse,
    NativeMessageReferenceResponse,
    TrainingReviewItemResponse,
    TrainingNativeLineageResponse,
)


_NOW = datetime.now(UTC)


def test_memory_fact_contract_requires_declared_single_native_or_legacy_source() -> None:
    native = MemoryFactCreatePayload(source="native", native_source_message_id="raven-source-a")
    legacy = MemoryFactCreatePayload(source="legacy", source_message_id=uuid4())
    assert native.native_source_message_id == "raven-source-a"
    assert legacy.source_message_id is not None
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="native", source_message_id=uuid4())
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="legacy", source_message_id=uuid4(), native_source_message_id="raven-source-a")
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="native", native_source_message_id="raven-source-a", expires_at=_NOW - timedelta(seconds=1))


def test_chat_contracts_preserve_exactly_one_legacy_or_native_identity() -> None:
    native_conversation = NativeConversationReferenceResponse(site="raven.localhost", conversation_channel_id="thread-a")
    native_message = NativeMessageReferenceResponse(
        site="raven.localhost", conversation_channel_id="thread-a", message_channel_id="parent-a", message_id="source-a"
    )
    header = ChatHeaderResponse(
        source="native", native_conversation=native_conversation, title=None, title_source=None,
        created_at="2026-10-01T12:00:00Z", last_activity_at="2026-10-01T12:00:00Z",
        last_activity_is_creation_fallback=True,
    )
    message = ChatMessageResponse(source="native", native_message=native_message, role="user", content="question", timestamp="2026-10-01T12:00:00Z")
    assert header.chat_id is None and message.message_id is None
    with pytest.raises(ValidationError):
        ChatHeaderResponse(source="native", native_conversation=native_conversation)
    with pytest.raises(ValidationError):
        ChatMessageResponse(source="native", message_id=uuid4(), native_message=native_message, role="user", content="question", timestamp="now")


def test_analytics_and_training_contracts_reject_lineage_or_count_mismatch() -> None:
    summary = AnalyticsSummaryResponse(
        window=AnalyticsWindowResponse(start_at="2026-10-01T00:00:00Z", end_at="2026-10-02T00:00:00Z"),
        chat_events=AnalyticsChatEventsResponse(count=1, open_count=1, observed_unique_sessions=1, observed_focus_seconds=0, focus_pair_count=0, focus_unmatched_count=1),
        questions=2,
        question_scope=AnalyticsQuestionScopeResponse(legacy_projection_count=0, native_accepted_count=2, native_basis="accepted_native_answer_jobs"),
        model_runs=AnalyticsModelRunsResponse(
            count=1,
            outcomes=AnalyticsRunOutcomesResponse(succeeded=1, failed=0, uncertain=0, started=0, cancelled=0),
            usage=AnalyticsUsageResponse(known_run_count=0, unknown_run_count=1, input_unknown_count=1, output_unknown_count=1, total_unknown_count=1),
        ),
        latency_ms=AnalyticsLatencyResponse(sample_count=0, scope="gateway_call_only"),
        peak_hours=[AnalyticsPeakHourResponse(timezone="Africa/Khartoum", hour_start="2026-10-01T12:00:00Z", event_count=1, observed_unique_sessions=1)],
        chats=[AnalyticsChatMetricsResponse(source="native", native_conversation=NativeConversationReferenceResponse(site="raven.localhost", conversation_channel_id="thread-a"), event_count=1, open_count=1, observed_unique_sessions=1, question_count=2, model_run_count=1)],
    )
    assert summary.questions == 2
    with pytest.raises(ValueError):
        summary.model_copy(update={"questions": 1}).validate_question_provenance_total()

    lineage = TrainingNativeLineageResponse(site="raven.localhost", conversation_channel_id="thread-a", question_message_id="question-a", answer_message_id="answer-a")
    assert TrainingReviewItemResponse(example_id=uuid4(), dataset_version="v1", prompt="q", completion="a", review_state="pending", eligible=False, review_version=0, source="native", native_lineage=lineage).native_lineage == lineage
    with pytest.raises(ValidationError):
        TrainingReviewItemResponse(example_id=uuid4(), dataset_version="v1", prompt="q", completion="a", review_state="pending", eligible=False, review_version=0, source="native")
