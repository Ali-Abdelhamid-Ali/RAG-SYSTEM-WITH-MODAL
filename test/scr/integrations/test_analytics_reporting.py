"""Native report serialization after the legacy chat projection was retired."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.crud.analytics import AnalyticsRepository
from scr.DB.crud.native_analytics import NativeAnalyticsRepository
from scr.DB.schemas.analytics import ModelRunFinish, ModelRunStart
from scr.DB.schemas.native_analytics import NativeChatEventCreate
from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef
from scr.integrations.analytics_reporting import AnalyticsReportService
from scr.integrations.api_contracts import AnalyticsSummaryResponse
from scr.stores.access.backend_client import StudentAccessContext


def _seed_native_answer_with_run(
    session: Session,
    *,
    access: StudentAccessContext,
    site: str,
    channel: str,
    question: str,
    source_revision: int,
    usage: tuple[int, int, int] | None,
) -> None:
    """Use the native job/run/event writers; provider values are synthetic."""
    source_id = f"source-{uuid4().hex}"
    RagChatJobRepository(session).accept_native_answer_in_transaction(
        access=access,
        job_id=uuid4(),
        site=site,
        channel_id=channel,
        question_message_id=source_id,
        source_revision=source_revision,
        question=question,
        question_digest=sha256(question.encode("utf-8")).hexdigest(),
        raven_reply_message_id=None,
        global_queue_limit=100,
        owner_queue_limit=100,
    )
    message = RavenMessageRef(
        owner_user_id=access.user_id,
        site=site,
        channel_id=channel,
        message_id=source_id,
    )
    run_id = uuid4()
    analytics = AnalyticsRepository(session)
    analytics.start_model_run(
        owner=access,
        payload=ModelRunStart(
            run_id=run_id,
            native_ref=message,
            native_source_revision=source_revision,
            invocation_kind="answer",
            provider="synthetic-provider",
            configured_model="synthetic-model",
            logical_request_id=str(uuid4()),
            prompt_messages=[{"role": "user", "content": question}],
            request_parameters={"model": "synthetic-model", "max_tokens": 8},
        ),
    )
    finish = {
        "outcome": "succeeded",
        "latency_ms": 7,
        "finish_reason": "stop",
    }
    if usage is not None:
        finish.update(
            input_tokens=usage[0],
            output_tokens=usage[1],
            total_tokens=usage[2],
            usage_source="upstream_reported",
        )
    analytics.finish_model_run(
        owner=access,
        run_id=run_id,
        native_ref=message,
        native_source_revision=source_revision,
        payload=ModelRunFinish(**finish),
    )
    NativeAnalyticsRepository(session).record_event(
        reference=RavenConversationRef(
            owner_user_id=access.user_id,
            site=site,
            channel_id=channel,
        ),
        payload=NativeChatEventCreate(
            event_id=uuid4(),
            ui_session_id=uuid4(),
            event_type="open",
        ),
    )


@pytest.mark.non_rag_mariadb
def test_summary_serializes_native_conversation_identity_without_str_none(migrated_native_schema) -> None:
    owner = "synthetic.student@example.invalid"
    access = StudentAccessContext(owner, "student", ())
    channel = f"thread-{uuid4().hex}"
    question = "synthetic report question"
    with Session(migrated_native_schema) as session:
        RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access,
            job_id=uuid4(),
            site="synthetic.test",
            channel_id=channel,
            question_message_id=f"source-{uuid4().hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode()).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        session.commit()

    now = datetime.now(UTC)
    report = asyncio.run(
        AnalyticsReportService(session_factory=sessionmaker(bind=migrated_native_schema)).summary(
            start_at=now - timedelta(minutes=1),
            end_at=now + timedelta(minutes=1),
            limit=100,
            owner_user_id=owner,
        )
    )
    # This is the exact response model used by both local/admin endpoints.
    AnalyticsSummaryResponse.model_validate(report)
    row = next(item for item in report["chats"] if item["native_conversation"]["conversation_channel_id"] == channel)
    assert row["source"] == "native"
    assert row["chat_id"] is None
    assert row["native_conversation"] == {"site": "synthetic.test", "conversation_channel_id": channel}


@pytest.mark.non_rag_mariadb
def test_summary_scopes_native_owner_across_sites_and_keeps_unknown_usage_null_without_content(
    migrated_native_schema,
) -> None:
    """The ordinary summary is aggregate-only, owner-scoped, and native-only."""
    owner_a = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    owner_b = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    owner_a_site_one = f"thread-{uuid4().hex}"
    owner_a_site_two = f"thread-{uuid4().hex}"
    owner_b_channel = f"thread-{uuid4().hex}"
    private_a = "SYNTHETIC_PRIVATE_OWNER_A_QUESTION"
    private_b = "SYNTHETIC_PRIVATE_OWNER_B_QUESTION"
    with Session(migrated_native_schema) as session:
        # Known zero usage is a truthful provider value.  It must not be
        # confused with the next synthetic run's unknown usage (all NULL).
        _seed_native_answer_with_run(
            session,
            access=owner_a,
            site="synthetic.site.one",
            channel=owner_a_site_one,
            question=private_a,
            source_revision=1,
            usage=(0, 0, 0),
        )
        _seed_native_answer_with_run(
            session,
            access=owner_a,
            site="synthetic.site.two",
            channel=owner_a_site_two,
            question="SYNTHETIC_PRIVATE_OWNER_A_UNKNOWN_USAGE",
            source_revision=1,
            usage=None,
        )
        _seed_native_answer_with_run(
            session,
            access=owner_b,
            site="synthetic.site.one",
            channel=owner_b_channel,
            question=private_b,
            source_revision=1,
            usage=(3, 4, 7),
        )
        session.commit()

    now = datetime.now(UTC)
    service = AnalyticsReportService(session_factory=sessionmaker(bind=migrated_native_schema))
    report = asyncio.run(
        service.summary(
            start_at=now - timedelta(minutes=2),
            end_at=now + timedelta(minutes=2),
            limit=100,
            owner_user_id=owner_a.user_id,
        )
    )

    response = AnalyticsSummaryResponse.model_validate(report)
    assert report["questions"] == 2
    assert report["question_scope"] == {
        "legacy_projection_count": 0,
        "native_accepted_count": 2,
        "native_basis": "accepted_native_answer_jobs",
    }
    assert report["model_runs"]["usage"] == {
        "known_run_count": 1,
        "unknown_run_count": 1,
        "input_tokens": 0,
        "input_unknown_count": 1,
        "output_tokens": 0,
        "output_unknown_count": 1,
        "total_tokens": 0,
        "total_unknown_count": 1,
    }
    conversations = {row["native_conversation"]["conversation_channel_id"]: row for row in report["chats"]}
    assert set(conversations) == {owner_a_site_one, owner_a_site_two}
    assert {row["native_conversation"]["site"] for row in conversations.values()} == {
        "synthetic.site.one",
        "synthetic.site.two",
    }
    # Reports intentionally contain no transcript, prompt snapshot, owner, or
    # provider request values.  This checks the serialized public shape, not
    # merely the repository aggregate object.
    # MariaDB aggregation can return Decimal values internally; the declared
    # FastAPI response model is the serialization boundary exposed to callers.
    serialized = response.model_dump_json()
    assert private_a not in serialized
    assert private_b not in serialized
    assert owner_a.user_id not in serialized
    assert owner_b.user_id not in serialized
    assert "prompt_messages" not in serialized


def test_summary_rejects_invalid_window_owner_scope_and_limit_without_opening_a_database() -> None:
    service = AnalyticsReportService(session_factory=lambda: pytest.fail("invalid input must not open a session"))
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="offset"):
        asyncio.run(service.summary(start_at=now.replace(tzinfo=None), end_at=now, limit=1))
    with pytest.raises(ValueError, match="positive"):
        asyncio.run(service.summary(start_at=now, end_at=now, limit=1))
    with pytest.raises(ValueError, match="31 days"):
        asyncio.run(service.summary(start_at=now - timedelta(days=32), end_at=now, limit=1))
    with pytest.raises(ValueError, match="only one owner"):
        asyncio.run(
            service.summary(
                start_at=now - timedelta(minutes=1),
                end_at=now,
                limit=1,
                owner_user_id="synthetic.student@example.invalid",
                dev_session_digest="a" * 64,
            )
        )

    # The report service validates window/ownership before the thread hop;
    # limit is a repository bound and needs a real guarded session.


@pytest.mark.non_rag_mariadb
@pytest.mark.parametrize("limit", [0, 366])
def test_summary_rejects_out_of_range_peak_limit_in_native_repository(migrated_native_schema, limit: int) -> None:
    now = datetime.now(UTC)
    service = AnalyticsReportService(session_factory=sessionmaker(bind=migrated_native_schema))
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(service.summary(start_at=now - timedelta(minutes=1), end_at=now + timedelta(minutes=1), limit=limit))
