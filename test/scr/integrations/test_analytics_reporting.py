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
from scr.DB.crud.conversation_activity import NativeConversationActivityRepository
from scr.DB.crud.model_runs import ModelRunRepository
from scr.DB.schemas.conversation_activity import NativeChatEventCreate
from scr.DB.schemas.model_run import ModelRunFinish, ModelRunStart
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
    analytics = ModelRunRepository(session)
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
    NativeConversationActivityRepository(session).record_event(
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
    # The development-session owner scope was removed with the retired
    # local-anonymous chat; the service no longer accepts it at all.
    with pytest.raises(TypeError):
        asyncio.run(
            service.summary(
                start_at=now - timedelta(minutes=1),
                end_at=now,
                limit=1,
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


# ---------------------------------------------------------------------------
# Golden report: the analytics read model split (ق-ل, 2026-10-11)
# ---------------------------------------------------------------------------
#
# ``crud/analytics.py`` used to join ``answering``'s ``rag_chat_jobs`` and
# ``model_runs`` tables directly.  Since the split it reads them only through
# the read model ``answering`` publishes (``scr/DB/crud/answer_read_model.py``).
# The expected documents below were produced by the PRE-split repository on
# the same fixed rows, so this test proves the report a caller receives did not
# change.  Every row is inserted directly, with fixed timestamps, so the data
# does not depend on any writer that moved in the same change.

_GOLDEN_START = datetime(2026, 3, 1, tzinfo=UTC)
_GOLDEN_END = datetime(2026, 3, 8, tzinfo=UTC)
_GOLDEN_A = "golden.report.a@example.invalid"
_GOLDEN_B = "golden.report.b@example.invalid"


def _golden_key(*parts: object) -> str:
    return sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()


def _seed_golden_report_rows(session: Session) -> None:
    from uuid import UUID

    from scr.DB.models import ChatEvent, ModelRun, RagChatJob

    def at(day: int, hour: int, minute: int = 0, second: int = 0) -> datetime:
        return datetime(2026, 3, day, hour, minute, second)

    sessions = {name: UUID(int=index) for index, name in enumerate(("s1", "s2", "s3", "s4", "s5"), start=1)}
    events = (
        # owner A, golden.test/ch-1: a 300 s pair, an unmatched focus, a 480 s pair.
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "open", at(1, 10)),
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "focus", at(1, 10, 0, 5)),
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "blur", at(1, 10, 5, 5)),
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "focus", at(1, 10, 10)),
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "focus", at(1, 10, 12)),
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "close", at(1, 10, 20)),
        # owner A, golden.test/ch-2: a trailing unmatched focus.
        (_GOLDEN_A, "golden.test", "ch-2", "s2", "open", at(2, 14)),
        (_GOLDEN_A, "golden.test", "ch-2", "s2", "focus", at(2, 14, 1)),
        # owner A, other.test/ch-1: same channel name on another site.
        (_GOLDEN_A, "other.test", "ch-1", "s3", "open", at(3, 9)),
        # owner A, outside the window.
        (_GOLDEN_A, "golden.test", "ch-1", "s1", "open", at(9, 9)),
        # owner B: a focus whose blur is beyond the 4 h bound (unmatched).
        (_GOLDEN_B, "golden.test", "ch-9", "s4", "open", at(1, 10, 30)),
        (_GOLDEN_B, "golden.test", "ch-9", "s4", "focus", at(1, 10, 31)),
        (_GOLDEN_B, "golden.test", "ch-9", "s4", "blur", at(1, 15)),
        (_GOLDEN_B, "golden.test", "ch-9", "s5", "open", at(1, 10, 40)),
    )
    for index, (owner, site, channel, ui_session, event_type, received) in enumerate(events, start=1):
        session.add(ChatEvent(
            id=UUID(int=1000 + index), chat_id=None, raven_owner_user_id=owner, raven_site=site,
            raven_channel_id=channel, raven_provenance_key=_golden_key("event", index),
            ui_session_id=sessions[ui_session], event_type=event_type,
            bucket_started_at=received.replace(second=(received.second // 15) * 15), received_at=received,
        ))

    jobs = (
        (_GOLDEN_A, "golden.test", "ch-1", "answer", at(1, 10, 1)),
        (_GOLDEN_A, "golden.test", "ch-1", "answer", at(1, 11)),
        # A conversation that only the job ledger knows about.
        (_GOLDEN_A, "golden.test", "ch-3", "answer", at(4, 8)),
        (_GOLDEN_A, "golden.test", "ch-1", "answer", at(9, 8)),  # outside the window
        (_GOLDEN_A, "golden.test", "ch-1", "title", at(1, 12)),  # not a question
        (_GOLDEN_B, "golden.test", "ch-9", "answer", at(1, 10, 35)),
    )
    for index, (owner, site, channel, kind, accepted) in enumerate(jobs, start=1):
        question = f"golden question {index}"
        session.add(RagChatJob(
            id=UUID(int=2000 + index), job_key=_golden_key("job", index), kind=kind, owner_user_id=owner,
            site=site, channel_id=channel, question_message_id=f"golden-question-{index}",
            source_revision=1, question=question, question_digest=sha256(question.encode()).hexdigest(),
            state="delivered" if kind == "answer" else "queued", accepted_at=accepted, available_at=accepted,
            updated_at=accepted,
        ))

    runs = (
        # owner, site, channel, outcome, usage_source, (in, out, total), latency, started
        (_GOLDEN_A, "golden.test", "ch-1", "succeeded", "upstream_reported", (10, 20, 30), 100, at(1, 10, 2)),
        (_GOLDEN_A, "golden.test", "ch-1", "failed", None, (None, None, None), None, at(1, 11, 1)),
        # A conversation that only model telemetry knows about.
        (_GOLDEN_A, "golden.test", "ch-4", "uncertain", "unavailable", (None, None, None), 250, at(5, 7)),
        (_GOLDEN_A, "golden.test", "ch-4", "started", None, (None, None, None), None, at(5, 7, 5)),
        (_GOLDEN_A, "golden.test", "ch-1", "cancelled", "gateway_reported", (1, 2, 3), 50, at(6, 23, 59)),
        (_GOLDEN_A, "golden.test", "ch-1", "succeeded", "upstream_reported", (7, 7, 14), 9, at(9, 1)),  # outside
        (_GOLDEN_B, "golden.test", "ch-9", "succeeded", "upstream_reported", (5, 5, 10), 70, at(1, 10, 36)),
    )
    for index, (owner, site, channel, outcome, usage_source, usage, latency, started) in enumerate(runs, start=1):
        session.add(ModelRun(
            id=UUID(int=3000 + index), chat_id=None, raven_owner_user_id=owner, raven_site=site,
            raven_channel_id=channel, raven_triggering_message_id=f"golden-trigger-{index}",
            raven_source_revision=1, raven_provenance_key=_golden_key("run", index),
            logical_request_id=str(UUID(int=4000 + index)), invocation_kind="answer", outcome=outcome,
            provider="golden-provider", configured_model="golden-model", started_at=started,
            completed_at=None if outcome == "started" else started, latency_ms=latency,
            input_tokens=usage[0], output_tokens=usage[1], total_tokens=usage[2], usage_source=usage_source,
        ))


def _golden_reports(engine) -> dict[str, object]:
    from scr.DB.crud.ownership import DevSessionOwner

    with Session(engine) as session:
        _seed_golden_report_rows(session)
        session.commit()
    service = AnalyticsReportService(session_factory=sessionmaker(bind=engine))
    reports: dict[str, object] = {}
    for label, owner, limit in (
        ("all_owners", None, 24),
        ("owner_a", _GOLDEN_A, 24),
        ("owner_a_limit_2", _GOLDEN_A, 2),
        ("owner_b", _GOLDEN_B, 24),
        ("unknown_owner", "golden.report.nobody@example.invalid", 24),
    ):
        report = asyncio.run(service.summary(
            start_at=_GOLDEN_START, end_at=_GOLDEN_END, limit=limit, owner_user_id=owner,
        ))
        # The serialized response model is the boundary a caller sees.
        reports[label] = AnalyticsSummaryResponse.model_validate(report).model_dump(mode="json")
    dev_owner = DevSessionOwner("d" * 64)
    with Session(engine) as session:
        repository = AnalyticsRepository(session)
        summary = repository.aggregate_summary(owner=dev_owner, start_at=_GOLDEN_START, end_at=_GOLDEN_END)
        metrics = repository.aggregate_owned_chat_metrics(
            owner=dev_owner, start_at=_GOLDEN_START, end_at=_GOLDEN_END, limit=24,
        )
    reports["dev_session_owner"] = {
        "question_count": summary.question_count,
        "model_run_count": summary.model_run_count,
        "event_count": summary.event_count,
        "chat_metrics": len(metrics),
    }
    return reports


@pytest.mark.non_rag_mariadb
def test_report_documents_are_byte_identical_to_the_pre_split_repository(migrated_native_schema) -> None:
    import json

    from pathlib import Path

    reports = _golden_reports(migrated_native_schema)
    rendered = json.dumps(reports, sort_keys=True, indent=1) + "\n"
    golden = Path(__file__).with_name("analytics_report_golden.json").read_text(encoding="utf-8")
    # Anti-vacuity: the fixture exercises every report section with non-zero data.
    assert reports["owner_a"]["chats"] and reports["all_owners"]["peak_hours"]
    assert reports["owner_a"]["model_runs"]["count"] == 5 and reports["all_owners"]["questions"] == 4
    assert rendered == golden
