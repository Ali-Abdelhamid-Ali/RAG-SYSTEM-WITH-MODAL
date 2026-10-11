"""Bounded, content-free analytics summaries and privileged curated export."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import anyio

from scr.stores.access import StudentAccessContext
from scr.DB.crud.analytics import AnalyticsRepository, TrainingExampleCursor


KHARTOUM = ZoneInfo("Africa/Khartoum")
_MAX_WINDOW = timedelta(days=31)


class AnalyticsReportService:
    """Read repository aggregates only; ordinary reports never return text."""

    def __init__(self, *, session_factory: Any) -> None:
        self._session_factory = session_factory

    async def summary(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
        limit: int,
        owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        # The development-session owner scope (``dev_session_digest``) was
        # removed on 2026-10-06: it named the retired local-anonymous chat,
        # whose records carry no native Raven provenance, and no route ever
        # passed it.  A report is either all owners or one verified ERP user.
        start_at, end_at = _utc_instant(start_at), _utc_instant(end_at)
        if end_at <= start_at or end_at - start_at > _MAX_WINDOW:
            raise ValueError("report window must be positive and at most 31 days")

        def read() -> dict[str, Any]:

            owner: StudentAccessContext | None
            if owner_user_id is not None:
                owner = StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=())
            else:
                owner = None
            with self._session_factory() as session:
                repository = AnalyticsRepository(session)
                aggregate = repository.aggregate_summary(owner=owner, start_at=start_at, end_at=end_at)
                peaks = repository.aggregate_activity_peaks(
                    owner=owner,
                    start_at=start_at,
                    end_at=end_at,
                    granularity="hour",
                    limit=limit,
                )
                chat_metrics = (
                    repository.aggregate_owned_chat_metrics(
                        owner=owner,
                        start_at=start_at,
                        end_at=end_at,
                        limit=limit,
                    )
                    if owner is not None
                    else ()
                )
                return {
                    "window": {"start_at": _rfc3339(start_at), "end_at": _rfc3339(end_at)},
                    "chat_events": {
                        "count": aggregate.event_count,
                        "open_count": aggregate.open_count,
                        "observed_unique_sessions": aggregate.active_sessions,
                        # This is a conservative count of bounded
                        # server-received focus→blur/close pairs, never an
                        # inferred total session duration.
                        "observed_focus_seconds": aggregate.observed_focus_seconds,
                        "focus_pair_count": aggregate.focus_pair_count,
                        "focus_unmatched_count": aggregate.focus_unmatched_count,
                    },
                    "questions": aggregate.question_count,
                    "question_scope": {
                        "legacy_projection_count": aggregate.legacy_question_count,
                        "native_accepted_count": aggregate.native_accepted_question_count,
                        "native_basis": "accepted_native_answer_jobs",
                    },
                    "model_runs": {
                        "count": aggregate.model_run_count,
                        "outcomes": {
                            "succeeded": aggregate.succeeded_run_count,
                            "failed": aggregate.failed_run_count,
                            "uncertain": aggregate.uncertain_run_count,
                            "started": aggregate.started_run_count,
                            "cancelled": aggregate.cancelled_run_count,
                        },
                        "usage": {
                            "known_run_count": aggregate.known_usage_run_count,
                            "unknown_run_count": aggregate.unknown_usage_run_count,
                            "input_tokens": aggregate.input_tokens,
                            "input_unknown_count": aggregate.input_tokens_unknown_count,
                            "output_tokens": aggregate.output_tokens,
                            "output_unknown_count": aggregate.output_tokens_unknown_count,
                            "total_tokens": aggregate.total_tokens,
                            "total_unknown_count": aggregate.total_tokens_unknown_count,
                        },
                    },
                    "latency_ms": {
                        "sample_count": aggregate.latency_count,
                        "average": aggregate.average_latency_ms,
                        "scope": "gateway_call_only",
                    },
                    "peak_hours": [
                        {
                            "timezone": "Africa/Khartoum",
                            "hour_start": _khartoum_time(bucket.started_at),
                            "event_count": bucket.event_count,
                            "observed_unique_sessions": bucket.active_sessions,
                        }
                        for bucket in peaks
                    ],
                    "chats": [
                        {
                            "source": metric.source,
                            "chat_id": str(metric.chat_id) if metric.chat_id is not None else None,
                            "native_conversation": (
                                {"site": metric.raven_site, "conversation_channel_id": metric.raven_channel_id}
                                if metric.source == "native" else None
                            ),
                            "event_count": metric.event_count,
                            "open_count": metric.open_count,
                            "observed_unique_sessions": metric.active_sessions,
                            "question_count": metric.question_count,
                            "model_run_count": metric.model_run_count,
                            "input_tokens": metric.input_tokens,
                            "output_tokens": metric.output_tokens,
                            "total_tokens": metric.total_tokens,
                        }
                        for metric in chat_metrics
                    ],
                }

        return await anyio.to_thread.run_sync(read)

    async def export_training(
        self,
        *,
        dataset_version: str,
        cursor: str | None,
        limit: int,
        cursor_secret: str,
    ) -> dict[str, Any]:
        """Export only reviewed, eligible curated snapshots via a signed cursor."""
        before = _decode_cursor(cursor, dataset_version=dataset_version, secret=cursor_secret) if cursor else None

        def read() -> dict[str, Any]:

            with self._session_factory() as session:
                rows = AnalyticsRepository(session).export_approved_training_examples(
                    dataset_version=dataset_version,
                    before=before,
                    limit=limit + 1,
                )
                selected, has_more = rows[:limit], len(rows) > limit
                next_cursor = (
                    _encode_cursor(selected[-1], dataset_version=dataset_version, secret=cursor_secret)
                    if has_more and selected
                    else None
                )
                return {
                    "examples": [
                        {
                            "example_id": str(row.id),
                            "dataset_version": row.dataset_version,
                            "prompt": row.prompt_snapshot,
                            "completion": row.completion_snapshot,
                            "source_feedback_id": str(row.source_feedback_id) if row.source_feedback_id else None,
                            "model_run_id": str(row.model_run_id) if row.model_run_id else None,
                            **_training_lineage(row),
                        }
                        for row in selected
                    ],
                    "next_cursor": next_cursor,
                    "has_more": has_more,
                }

        return await anyio.to_thread.run_sync(read)

    async def list_training(
        self,
        *,
        review_state: str | None,
        dataset_version: str | None,
        cursor: str | None,
        limit: int,
        cursor_secret: str,
    ) -> dict[str, Any]:
        """Let a trusted reviewer inspect a bounded draft page before deciding."""
        cursor_dataset = dataset_version or ""
        before = _decode_cursor(cursor, dataset_version=cursor_dataset, secret=cursor_secret) if cursor else None

        def read() -> dict[str, Any]:

            with self._session_factory() as session:
                rows = AnalyticsRepository(session).list_training_examples(
                    review_state=review_state,
                    dataset_version=dataset_version,
                    before=before,
                    limit=limit + 1,
                )
                selected, has_more = rows[:limit], len(rows) > limit
                next_cursor = (
                    _encode_cursor(selected[-1], dataset_version=cursor_dataset, secret=cursor_secret)
                    if has_more and selected
                    else None
                )
                return {
                    "examples": [
                        {
                            "example_id": str(row.id),
                            "dataset_version": row.dataset_version,
                            "prompt": row.prompt_snapshot,
                            "completion": row.completion_snapshot,
                            "review_state": row.review_state,
                            "eligible": row.eligible,
                            "review_version": row.review_version,
                            "source_feedback_id": str(row.source_feedback_id) if row.source_feedback_id else None,
                            **_training_lineage(row),
                        }
                        for row in selected
                    ],
                    "next_cursor": next_cursor,
                    "has_more": has_more,
                }

        return await anyio.to_thread.run_sync(read)



def _training_lineage(row: Any) -> dict[str, object]:
    """Expose stored lineage to the privileged curation surfaces.

    Native rows cannot be represented as a missing legacy UUID; their exact
    Raven references are returned explicitly.  The transcript snapshots remain
    restricted to the existing trusted training routes.

    A projection-lineage row (``chat_id`` set) cannot exist at the Alembic
    head -- ``20261002`` refused to retire the projection while any
    ``training_examples.chat_id`` was set, and the only writer of such rows was
    retired -- so one is refused like any other incomplete lineage rather than
    reported under the retired ``"legacy"`` source.
    """
    if row.chat_id is not None:
        raise ValueError("training row carries a retired projection lineage")
    if not all((row.raven_site, row.raven_channel_id, row.raven_question_message_id, row.raven_answer_message_id)):
        raise ValueError("native training row has incomplete stored lineage")
    return {
        "source": "native",
        "native_lineage": {
            "site": row.raven_site,
            "conversation_channel_id": row.raven_channel_id,
            "question_message_id": row.raven_question_message_id,
            "answer_message_id": row.raven_answer_message_id,
        },
    }


def _rfc3339(value: datetime) -> str:
    normalized = value if value.tzinfo else value.replace(tzinfo=UTC)
    return normalized.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _khartoum_time(value: datetime | str) -> str:
    """Serialize the repository's already Khartoum-local aggregation bucket."""
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        parsed = value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KHARTOUM)
    return parsed.astimezone(KHARTOUM).isoformat()


def _utc_instant(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("report timestamps must include an offset")
    return value.astimezone(UTC)


def _encode_cursor(row: Any, *, dataset_version: str, secret: str) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "dataset": dataset_version,
            "created": _rfc3339(row.created_at),
            "id": str(row.id),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def _decode_cursor(value: str, *, dataset_version: str, secret: str) -> Any:

    if (
        not isinstance(value, str)
        or len(value) > 1024
        or not value.isascii()
        or "." not in value
    ):
        raise ValueError("export cursor is invalid")
    encoded, signature = value.rsplit(".", 1)
    if not encoded or not signature or any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for char in encoded):
        raise ValueError("export cursor is invalid")
    expected = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("export cursor is invalid")
    try:
        decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(decoded)
        if payload.get("v") != 1 or payload.get("dataset") != dataset_version:
            raise ValueError
        created = datetime.fromisoformat(payload["created"].replace("Z", "+00:00"))
        return TrainingExampleCursor(created_at=created, example_id=UUID(payload["id"]))
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError("export cursor is invalid") from exc
