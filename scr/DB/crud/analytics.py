"""Short-transaction, owner-scoped persistence for chat analytics.

Reports read ``answering``'s ``rag_chat_jobs`` and ``model_runs`` only through
the read model that slice publishes (``scr/DB/crud/answer_read_model.py``),
never by naming its tables (the user's decision ق-ل, 2026-10-11).  The
``model_runs`` writes that used to live here moved to ``crud/model_runs.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, false, func, literal, literal_column, or_, select, union_all
from sqlalchemy.orm import Session

from scr.DB.crud.answer_read_model import accepted_answer_questions, native_model_runs
from scr.stores.access import StudentAccessContext

from ..models.base import utc_now
from ..models.chat_event import ChatEvent
from ..models.training_example import TrainingExample
from ..schemas.analytics import (
    TrainingExampleEdit,
    TrainingExampleReview,
)
from ..validation import (
    VALID_MODEL_RUN_REVIEW_STATES,
    validate_access_user_id,
    validate_analytics_choice,
    validate_analytics_identifier,
    validate_uuid,
)
from .ownership import DevSessionOwner


# A browser may be suspended without sending blur/close for a long time.  A
# server-received pair beyond this bound is not evidence of active reading.
_MAX_OBSERVED_FOCUS_SECONDS = 4 * 60 * 60

class AnalyticsConflict(ValueError):
    """An idempotency key or immutable analytics binding conflicts."""


class AnalyticsNotFound(PermissionError):
    """An analytics source is absent or inaccessible in the trusted chat."""


@dataclass(frozen=True)
class ChatAnalyticsMetrics:
    """One retained native conversation aggregate; no UUID projection is invented."""

    source: str
    chat_id: UUID | None
    raven_site: str | None
    raven_channel_id: str | None
    event_count: int
    open_count: int
    active_sessions: int
    question_count: int
    legacy_question_count: int
    native_accepted_question_count: int
    model_run_count: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


@dataclass(frozen=True)
class ActivityBucket:
    started_at: datetime | str
    event_count: int
    active_sessions: int


@dataclass(frozen=True)
class AnalyticsSummary:
    event_count: int
    open_count: int
    active_sessions: int
    observed_focus_seconds: int
    focus_pair_count: int
    focus_unmatched_count: int
    question_count: int
    legacy_question_count: int
    native_accepted_question_count: int
    model_run_count: int
    succeeded_run_count: int
    failed_run_count: int
    uncertain_run_count: int
    started_run_count: int
    cancelled_run_count: int
    known_usage_run_count: int
    unknown_usage_run_count: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    input_tokens_unknown_count: int
    output_tokens_unknown_count: int
    total_tokens_unknown_count: int
    latency_count: int
    average_latency_ms: float | None


@dataclass(frozen=True)
class TrainingExampleCursor:
    created_at: datetime
    example_id: UUID


class AnalyticsRepository:
    """Repositories never commit; callers keep each database write transaction short."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def review_training_example(
        self, *, example_id: UUID, reviewer_user_id: str, payload: TrainingExampleReview
    ) -> TrainingExample:
        validate_uuid(example_id, "example_id")
        reviewer = validate_access_user_id(reviewer_user_id)
        example = self._session.scalar(select(TrainingExample).where(TrainingExample.id == example_id).with_for_update())
        if example is None:
            raise AnalyticsNotFound("training example is not available")
        if example.review_version != payload.expected_review_version:
            raise AnalyticsConflict("training example review is out of date")
        example.review_state = payload.review_state
        example.eligible = payload.review_state == "approved"
        example.reviewer_user_id = reviewer
        example.reviewed_at = utc_now()
        example.review_version += 1
        return example

    def edit_training_draft(self, *, example_id: UUID, payload: TrainingExampleEdit) -> TrainingExample:
        """Invalidate a reviewed target correction for a fresh human decision.

        The canonical question and dataset version remain immutable; only the
        curated completion can be corrected after a rejected or wrong review.
        """

        validate_uuid(example_id, "example_id")
        example = self._session.scalar(select(TrainingExample).where(TrainingExample.id == example_id).with_for_update())
        if example is None:
            raise AnalyticsNotFound("training example is not available")
        if example.review_version != payload.expected_review_version:
            raise AnalyticsConflict("training example review is out of date")
        example.completion_snapshot = payload.completion_snapshot
        example.review_state = "pending"
        example.eligible = False
        example.reviewer_user_id = None
        example.reviewed_at = None
        example.review_version += 1
        return example

    def aggregate_owned_chat_metrics(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        start_at: datetime,
        end_at: datetime,
        limit: int,
    ) -> tuple[ChatAnalyticsMetrics, ...]:
        """Return bounded native conversation metrics after projection retirement.

        The current schema has no ``chats`` or ``messages`` table. Native
        conversation keys are therefore the authoritative owner/site/channel
        provenance, never a fabricated UUID. Development-session records have
        no native Raven provenance and return no rows here.
        """
        start, end = _analytics_window(start_at, end_at, limit)
        if isinstance(owner, DevSessionOwner):
            return ()
        user_id = validate_access_user_id(owner.user_id)
        event_keys = select(
            ChatEvent.raven_site.label("site"), ChatEvent.raven_channel_id.label("channel")
        ).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        )
        # ``answering``'s published projections, each a fresh alias: a
        # question is an accepted native answer job, a run a native model run,
        # both already restricted to the window.
        job_rows = accepted_answer_questions(start_at=start, end_at=end, name="native_analytics_job_keys")
        job_keys = select(
            job_rows.c.site.label("site"), job_rows.c.channel_id.label("channel")
        ).where(job_rows.c.owner_user_id == user_id)
        run_rows = native_model_runs(start_at=start, end_at=end, name="native_analytics_run_keys")
        run_keys = select(
            run_rows.c.site.label("site"), run_rows.c.channel_id.label("channel")
        ).where(run_rows.c.owner_user_id == user_id)
        keys = union_all(event_keys, job_keys, run_keys).subquery("native_analytics_keys")
        conversations = select(keys.c.site, keys.c.channel).where(
            keys.c.site.is_not(None), keys.c.channel.is_not(None)
        ).group_by(keys.c.site, keys.c.channel).subquery("native_analytics_conversations")
        events = select(func.count()).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        opens = select(func.count()).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.event_type == "open", ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        sessions = select(func.count(func.distinct(ChatEvent.ui_session_id))).where(
            ChatEvent.chat_id.is_(None), ChatEvent.raven_owner_user_id == user_id,
            ChatEvent.raven_site == conversations.c.site, ChatEvent.raven_channel_id == conversations.c.channel,
            ChatEvent.received_at >= start, ChatEvent.received_at < end,
        ).scalar_subquery()
        question_rows = accepted_answer_questions(start_at=start, end_at=end, name="native_analytics_questions")
        questions = select(func.count()).select_from(question_rows).where(
            question_rows.c.owner_user_id == user_id,
            question_rows.c.site == conversations.c.site, question_rows.c.channel_id == conversations.c.channel,
        ).scalar_subquery()

        def run_aggregate(aggregate, name: str):
            rows = native_model_runs(start_at=start, end_at=end, name=name)
            return select(aggregate(rows)).select_from(rows).where(
                rows.c.owner_user_id == user_id,
                rows.c.site == conversations.c.site, rows.c.channel_id == conversations.c.channel,
            ).scalar_subquery()

        runs = run_aggregate(lambda rows: func.count(), "native_analytics_runs")
        input_tokens = run_aggregate(lambda rows: func.sum(rows.c.input_tokens), "native_analytics_input_tokens")
        output_tokens = run_aggregate(lambda rows: func.sum(rows.c.output_tokens), "native_analytics_output_tokens")
        total_tokens = run_aggregate(lambda rows: func.sum(rows.c.total_tokens), "native_analytics_total_tokens")
        rows = self._session.execute(
            select(
                literal("native"), literal(None), conversations.c.site, conversations.c.channel,
                events, opens, sessions, questions, literal(0), questions, runs,
                input_tokens, output_tokens, total_tokens,
            ).order_by(conversations.c.site.asc(), conversations.c.channel.asc()).limit(limit)
        ).all()
        return tuple(ChatAnalyticsMetrics(*row) for row in rows)

    def aggregate_summary(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ) -> AnalyticsSummary:
        """Aggregate retained native provenance without querying retired projections."""
        start, end = _analytics_window(start_at, end_at, 1)
        if end - start > timedelta(days=31):
            raise ValueError("summary window must not exceed 31 days")
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        session_rows = (
            select(
                event_rows.c.scope_kind, event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site, event_rows.c.raven_channel_id, event_rows.c.ui_session_id,
            )
            .group_by(
                event_rows.c.scope_kind, event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site, event_rows.c.raven_channel_id, event_rows.c.ui_session_id,
            )
            .subquery("analytics_event_sessions")
        )
        event_row = self._session.execute(
            select(
                func.count().label("event_count"),
                func.sum(case((event_rows.c.event_type == "open", 1), else_=0)).label("open_count"),
                select(func.count()).select_from(session_rows).scalar_subquery().label("active_sessions"),
            ).select_from(event_rows)
        ).one()
        focus_row = self._aggregate_observed_focus(owner=owner, start_at=start, end_at=end)
        question_rows = accepted_answer_questions(start_at=start, end_at=end, name="analytics_native_questions")
        native_question_row = self._session.execute(
            select(func.count().label("question_count")).select_from(question_rows).where(
                *self._native_owner_scope(owner, question_rows),
            )
        ).one()
        run_rows = native_model_runs(start_at=start, end_at=end, name="analytics_native_runs")
        native_run_row = self._session.execute(
            self._model_run_aggregate_statement(run_rows, self._native_owner_scope(owner, run_rows))
        ).one()
        run_fields = (
            "model_run_count", "succeeded_run_count", "failed_run_count", "uncertain_run_count",
            "started_run_count", "cancelled_run_count", "known_usage_run_count", "unknown_usage_run_count",
            "input_tokens_unknown_count", "output_tokens_unknown_count", "total_tokens_unknown_count", "latency_count",
        )
        return AnalyticsSummary(
            event_count=int(event_row.event_count or 0),
            open_count=int(event_row.open_count or 0),
            active_sessions=int(event_row.active_sessions or 0),
            observed_focus_seconds=int(focus_row.observed_focus_seconds or 0),
            focus_pair_count=int(focus_row.focus_pair_count or 0),
            focus_unmatched_count=int(focus_row.focus_unmatched_count or 0),
            question_count=int(native_question_row.question_count or 0),
            legacy_question_count=0,
            native_accepted_question_count=int(native_question_row.question_count or 0),
            **{field: int(getattr(native_run_row, field) or 0) for field in run_fields},
            input_tokens=_optional_int(native_run_row.input_tokens),
            output_tokens=_optional_int(native_run_row.output_tokens),
            total_tokens=_optional_int(native_run_row.total_tokens),
            average_latency_ms=(float(native_run_row.average_latency_ms) if native_run_row.average_latency_ms is not None else None),
        )

    @staticmethod
    def _model_run_aggregate_statement(runs, scope):
        """Aggregate ``answering``'s ``native_model_runs`` projection ``runs``."""
        known_usage = runs.c.usage_source.in_(("upstream_reported", "gateway_reported"))
        unknown_usage = or_(runs.c.usage_source.is_(None), runs.c.usage_source == "unavailable")
        statement = select(
            func.count().label("model_run_count"),
            func.sum(case((runs.c.outcome == "succeeded", 1), else_=0)).label("succeeded_run_count"),
            func.sum(case((runs.c.outcome == "failed", 1), else_=0)).label("failed_run_count"),
            func.sum(case((runs.c.outcome == "uncertain", 1), else_=0)).label("uncertain_run_count"),
            func.sum(case((runs.c.outcome == "started", 1), else_=0)).label("started_run_count"),
            func.sum(case((runs.c.outcome == "cancelled", 1), else_=0)).label("cancelled_run_count"),
            func.sum(case((known_usage, 1), else_=0)).label("known_usage_run_count"),
            func.sum(case((unknown_usage, 1), else_=0)).label("unknown_usage_run_count"),
            func.sum(runs.c.input_tokens).label("input_tokens"),
            func.sum(runs.c.output_tokens).label("output_tokens"),
            func.sum(runs.c.total_tokens).label("total_tokens"),
            func.sum(case((runs.c.input_tokens.is_(None), 1), else_=0)).label("input_tokens_unknown_count"),
            func.sum(case((runs.c.output_tokens.is_(None), 1), else_=0)).label("output_tokens_unknown_count"),
            func.sum(case((runs.c.total_tokens.is_(None), 1), else_=0)).label("total_tokens_unknown_count"),
            func.count(runs.c.latency_ms).label("latency_count"),
            func.avg(runs.c.latency_ms).label("average_latency_ms"),
        ).select_from(runs)
        return statement.where(*scope)

    @staticmethod
    def _native_owner_scope(owner: StudentAccessContext | DevSessionOwner | None, rows):
        """Owner filter over an ``answering`` projection's ``owner_user_id``."""
        if owner is None:
            return ()
        if isinstance(owner, DevSessionOwner):
            # Native Raven jobs and runs always have a verified ERP owner.
            return (false(),)
        return (rows.c.owner_user_id == validate_access_user_id(owner.user_id),)

    @staticmethod
    def _native_event_owner_scope(owner: StudentAccessContext | DevSessionOwner | None):
        if owner is None:
            return ()
        if isinstance(owner, DevSessionOwner):
            # Native Raven events are always tied to an ERP owner.
            return (false(),)
        return (ChatEvent.raven_owner_user_id == validate_access_user_id(owner.user_id),)

    def _event_rows(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ):
        """Return retained native events only; legacy projections were retired."""
        return select(
            literal("native").label("scope_kind"),
            ChatEvent.id.label("id"),
            ChatEvent.chat_id.label("chat_id"),
            ChatEvent.raven_owner_user_id.label("raven_owner_user_id"),
            ChatEvent.raven_site.label("raven_site"),
            ChatEvent.raven_channel_id.label("raven_channel_id"),
            ChatEvent.ui_session_id.label("ui_session_id"),
            ChatEvent.event_type.label("event_type"),
            ChatEvent.bucket_started_at.label("bucket_started_at"),
            ChatEvent.received_at.label("received_at"),
        ).where(
            ChatEvent.chat_id.is_(None),
            ChatEvent.received_at >= start_at,
            ChatEvent.received_at < end_at,
            *self._native_event_owner_scope(owner),
        ).subquery("analytics_events")

    def _aggregate_observed_focus(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
    ):
        """Aggregate only closed, bounded server-received focus intervals.

        The window is intentionally applied before ``LEAD``: an event just
        outside a requested report range cannot manufacture duration inside it.
        Consecutive focus events therefore make the earlier focus unmatched,
        rather than counting overlapping browser signals twice.
        """

        event_rows = self._event_rows(owner=owner, start_at=start_at, end_at=end_at)
        partition = (
            event_rows.c.scope_kind,
            event_rows.c.chat_id,
            event_rows.c.raven_owner_user_id,
            event_rows.c.raven_site,
            event_rows.c.raven_channel_id,
            event_rows.c.ui_session_id,
        )
        next_type = func.lead(event_rows.c.event_type).over(
            partition_by=partition,
            order_by=(event_rows.c.received_at.asc(), event_rows.c.id.asc()),
        )
        next_received_at = func.lead(event_rows.c.received_at).over(
            partition_by=partition,
            order_by=(event_rows.c.received_at.asc(), event_rows.c.id.asc()),
        )
        ordered = (
            select(
                event_rows.c.event_type.label("event_type"),
                event_rows.c.received_at.label("received_at"),
                next_type.label("next_event_type"),
                next_received_at.label("next_received_at"),
            )
            .select_from(event_rows)
            .subquery("ordered_focus_events")
        )
        duration_seconds = func.timestampdiff(
            literal_column("SECOND"), ordered.c.received_at, ordered.c.next_received_at
        )
        is_focus = ordered.c.event_type == "focus"
        valid_pair = and_(
            is_focus,
            ordered.c.next_event_type.in_(("blur", "close")),
            ordered.c.next_received_at > ordered.c.received_at,
            duration_seconds <= _MAX_OBSERVED_FOCUS_SECONDS,
        )
        unmatched_focus = and_(
            is_focus,
            or_(
                ordered.c.next_event_type.is_(None),
                ordered.c.next_received_at.is_(None),
                ordered.c.next_event_type.not_in(("blur", "close")),
                ordered.c.next_received_at <= ordered.c.received_at,
                duration_seconds > _MAX_OBSERVED_FOCUS_SECONDS,
            ),
        )
        return self._session.execute(
            select(
                func.coalesce(func.sum(case((valid_pair, duration_seconds), else_=0)), 0).label(
                    "observed_focus_seconds"
                ),
                func.coalesce(func.sum(case((valid_pair, 1), else_=0)), 0).label("focus_pair_count"),
                func.coalesce(func.sum(case((unmatched_focus, 1), else_=0)), 0).label(
                    "focus_unmatched_count"
                ),
            ).select_from(ordered)
        ).one()

    def aggregate_activity_peaks(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner | None,
        start_at: datetime,
        end_at: datetime,
        granularity: str,
        limit: int,
    ) -> tuple[ActivityBucket, ...]:
        """Return bounded Khartoum-local day/hour buckets using a verified fixed offset."""

        start, end = _analytics_window(start_at, end_at, limit)
        offset_seconds = _khartoum_offset_seconds(start, end)
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        local_time = func.timestampadd(literal_column("SECOND"), offset_seconds, event_rows.c.received_at)
        if granularity == "day":
            bucket = func.date_format(local_time, "%Y-%m-%dT00:00:00")
        elif granularity == "hour":
            bucket = func.date_format(local_time, "%Y-%m-%dT%H:00:00")
        else:
            raise ValueError("granularity must be day or hour")
        session_buckets = (
            select(
                bucket.label("bucket_started_at"),
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
                func.count().label("event_count"),
            )
            .group_by(
                bucket,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
            )
            .subquery("analytics_peak_sessions")
        )
        rows = self._session.execute(
            select(
                session_buckets.c.bucket_started_at,
                func.sum(session_buckets.c.event_count).label("event_count"),
                func.count().label("active_sessions"),
            )
            .select_from(session_buckets)
            .group_by(session_buckets.c.bucket_started_at)
            .order_by(func.sum(session_buckets.c.event_count).desc(), session_buckets.c.bucket_started_at.desc())
            .limit(limit)
        ).all()
        return tuple(ActivityBucket(*row) for row in rows)

    def aggregate_owned_activity_buckets(
        self,
        *,
        owner: StudentAccessContext | DevSessionOwner,
        start_at: datetime,
        end_at: datetime,
        limit: int,
    ) -> tuple[ActivityBucket, ...]:
        """Return bounded UTC buckets; presentation converts them to Africa/Khartoum."""

        start, end = _analytics_window(start_at, end_at, limit)
        event_rows = self._event_rows(owner=owner, start_at=start, end_at=end)
        session_buckets = (
            select(
                event_rows.c.bucket_started_at,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
                func.count().label("event_count"),
            )
            .group_by(
                event_rows.c.bucket_started_at,
                event_rows.c.scope_kind,
                event_rows.c.chat_id,
                event_rows.c.raven_owner_user_id,
                event_rows.c.raven_site,
                event_rows.c.raven_channel_id,
                event_rows.c.ui_session_id,
            )
            .subquery("analytics_owned_bucket_sessions")
        )
        rows = self._session.execute(
            select(
                session_buckets.c.bucket_started_at,
                func.sum(session_buckets.c.event_count).label("event_count"),
                func.count().label("active_sessions"),
            )
            .select_from(session_buckets)
            .group_by(session_buckets.c.bucket_started_at)
            .order_by(session_buckets.c.bucket_started_at.desc())
            .limit(limit)
        ).all()
        return tuple(ActivityBucket(*row) for row in rows)

    def list_training_examples(
        self,
        *,
        review_state: str | None,
        dataset_version: str | None,
        before: TrainingExampleCursor | None,
        limit: int,
        eligible_only: bool = False,
    ) -> tuple[TrainingExample, ...]:
        """Bounded keyset listing for a route that has already authorized review access."""

        _validate_limit(limit, maximum=100)
        conditions = []
        if review_state is not None:
            conditions.append(TrainingExample.review_state == validate_analytics_choice(review_state, "review_state", VALID_MODEL_RUN_REVIEW_STATES))
        if dataset_version is not None:
            conditions.append(TrainingExample.dataset_version == validate_analytics_identifier(dataset_version, "dataset_version", nullable=False))
        if before is not None:
            validate_uuid(before.example_id, "before.example_id")
            timestamp = _database_utc(before.created_at)
            conditions.append(or_(TrainingExample.created_at < timestamp, and_(TrainingExample.created_at == timestamp, TrainingExample.id < before.example_id)))
        if eligible_only:
            conditions.append(TrainingExample.eligible.is_(True))
        return tuple(self._session.scalars(
            select(TrainingExample).where(*conditions).order_by(TrainingExample.created_at.desc(), TrainingExample.id.desc()).limit(limit)
        ))

    def export_approved_training_examples(
        self, *, dataset_version: str, before: TrainingExampleCursor | None, limit: int
    ) -> tuple[TrainingExample, ...]:
        """Return only explicitly approved, eligible records for a bounded trusted export."""

        _validate_limit(limit, maximum=100)
        return self.list_training_examples(
            review_state="approved", dataset_version=dataset_version, before=before, limit=limit, eligible_only=True
        )



def _optional_int(value: object | None) -> int | None:
    return None if value is None else int(value)


def _sum_optional(first: int | None, second: int | None) -> int | None:
    if first is None and second is None:
        return None
    return (first or 0) + (second or 0)


def _weighted_average(
    first: float | None, first_count: int | None, second: float | None, second_count: int | None
) -> float | None:
    left, right = first_count or 0, second_count or 0
    if not left and not right:
        return None
    return (((first or 0) * left) + ((second or 0) * right)) / (left + right)


def _database_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _analytics_window(start_at: datetime, end_at: datetime, limit: int) -> tuple[datetime, datetime]:
    _validate_limit(limit, maximum=365)
    start, end = _database_utc(start_at), _database_utc(end_at)
    if end <= start:
        raise ValueError("end_at must be after start_at")
    if end - start > timedelta(days=366):
        raise ValueError("analytics window must not exceed 366 days")
    return start, end


def _validate_limit(value: int, *, maximum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"limit must be between 1 and {maximum}")


def _khartoum_offset_seconds(start_at: datetime, end_at: datetime) -> int:
    zone = ZoneInfo("Africa/Khartoum")
    start_offset = start_at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    end_offset = end_at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    if start_offset is None or end_offset is None or start_offset != end_offset:
        raise ValueError("analytics window crosses a Khartoum offset transition")
    return int(start_offset.total_seconds())
