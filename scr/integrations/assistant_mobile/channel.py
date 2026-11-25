"""The mobile channel inside the dispatcher (WS3): history from the ledger, delivery = stored.

A mobile question is an ordinary native answer job in a ``mobile:`` channel
(``scr/shared/mobile_channel.py``), so the dispatcher runs it unchanged --
fences, leases, retrieval, generation, the stored answer, citations.  Only
two of its ports talk to Raven, and for a mobile channel there is no Raven:

* **History.**  ``MobileTurnHistory`` is a ``NativeRavenHistoryProvider``
  over ``rag_chat_jobs``: each answer job of the conversation is the
  student's message (``question``, at ``accepted_at``) and, once delivered,
  the assistant's reply (``answer_content``, at ``completed_at``, named by
  the receipt).  Every row is turned into a ``VerifiedRavenSource`` by the
  same ``RavenNativeSourceAdapter.verify_candidate`` a Raven row passes, so
  the dispatcher's own checks (owner, site, channel, order, revision) apply.
* **Delivery.**  ``MobileChannelDeliveryRouter`` is a ``DeliveryPort``
  (``raven_job_contract``) over two others: a mobile job goes to
  ``MobileStoredDelivery`` (``delivery.py``: the answer is already stored, the
  receipt is issued with no network call, and the app reads it with
  ``GET /v1/assistant/turns/{request_id}``), every other job to the Raven
  delivery client.

``MobileChannelHistoryRouter`` and ``MobileChannelDeliveryRouter`` pass every
other channel to the Raven port untouched, so Raven is unaffected.  Wired by
``RavenIntegration`` (``frappe_rest/composition.py``) in ``rest`` mode.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import LargeBinary, cast, func, or_, select

from scr.shared.job_attempt_memo import JobAttemptMemoSettings
from scr.DB.models.rag_chat_job import RagChatJob
from scr.integrations.assistant_mobile.delivery import MobileStoredDelivery
from scr.integrations.raven_job_contract import DeliveryPort, RavenDeliveryCallback, RavenDeliveryReceipt
from scr.integrations.raven_native_source import (
    RavenNativeSourceAdapter,
    RavenNativeSourceCandidate,
    RavenNativeSourceDenied,
    VerifiedRavenSource,
)
from scr.shared.mobile_channel import MOBILE_ASSISTANT_BOT_ID, is_mobile_channel
from scr.stores.access import StudentAccessContext

__all__ = [
    "MobileChannelDeliveryRouter",
    "MobileChannelHistoryRouter",
    "MobileTurnHistory",
    "mobile_question_source",
]

Role = Literal["user", "assistant"]


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _content_type(question: str) -> Literal["plain", "image_only"]:
    """A question with no text is the images alone (2026-11-10, parity with Raven B1)."""

    return "image_only" if question == "" else "plain"


def mobile_question_source(
    *, adapter: RavenNativeSourceAdapter, owner_user_id: str, channel_id: str, message_id: str, question: str,
    asked_at: datetime,
) -> VerifiedRavenSource:
    """The verified source of a new mobile question (acceptance, before any job exists)."""

    if not is_mobile_channel(channel_id):
        raise RavenNativeSourceDenied("not a mobile channel")
    candidate = RavenNativeSourceCandidate(
        owner_user_id=owner_user_id, assigned_bot_id=MOBILE_ASSISTANT_BOT_ID, conversation_channel_id=channel_id,
        message_channel_id=channel_id, source_title=None, channel_created_at=_aware(asked_at),
        channel_last_activity_at=_aware(asked_at), message_id=message_id, content=question,
        content_type=_content_type(question), message_created_at=_aware(asked_at), role="user", source_revision=0,
    )
    access = StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=())
    return adapter.verify_candidate(access=access, channel_id=channel_id, message_id=message_id, candidate=candidate)


class MobileTurnHistory:
    """``NativeRavenHistoryProvider`` of mobile conversations, read from ``rag_chat_jobs``."""

    def __init__(
        self, session_factory: Callable[[], Any], *, site: str, attempt_memo: JobAttemptMemoSettings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._adapter = RavenNativeSourceAdapter(site=site, resolver=self)
        # Plan 2026-11-23, Part 3 (أ)3: one answer attempt verifies its source and
        # then reads its history from the same rows; the second read reuses the
        # first (``RAVEN_JOB_ATTEMPT_MEMO_SECONDS``).  Both happen before the
        # attempt writes its answer; a summary or a delivery is another attempt.
        self._attempt_memo = attempt_memo if attempt_memo is not None else JobAttemptMemoSettings()

    # The adapter's resolver port: one message by id.
    def resolve(self, *, access: StudentAccessContext, site: str, channel_id: str, message_id: str) -> RavenNativeSourceCandidate:
        candidates = self._read_candidates(owner_user_id=access.user_id, site=site, channel_id=channel_id,
                                           message_id=message_id, limit=1)
        candidate = next((item for item in candidates if item.message_id == message_id), None)
        if candidate is None:
            raise RavenNativeSourceDenied("mobile message is not available")
        return candidate

    def _read_candidates(
        self, *, owner_user_id: str, site: str, channel_id: str, message_id: str, limit: int,
    ) -> list[RavenNativeSourceCandidate]:
        if not is_mobile_channel(channel_id):
            raise RavenNativeSourceDenied("not a mobile channel")
        conditions = (RagChatJob.kind == "answer", RagChatJob.chat_id.is_(None),
                      RagChatJob.owner_user_id == owner_user_id, RagChatJob.site == site,
                      RagChatJob.channel_id == channel_id,
                      cast(RagChatJob.owner_user_id, LargeBinary) == owner_user_id.encode("utf-8"),
                      cast(RagChatJob.site, LargeBinary) == site.encode("utf-8"),
                      cast(RagChatJob.channel_id, LargeBinary) == channel_id.encode("utf-8"))
        with self._session_factory() as session:
            source = session.scalars(select(RagChatJob).where(
                *conditions, or_(RagChatJob.question_message_id == message_id,
                                 RagChatJob.raven_reply_message_id == message_id),
            )).first()
            first = session.scalars(select(RagChatJob).where(*conditions).order_by(
                RagChatJob.accepted_at.asc(), RagChatJob.id.asc()).limit(1)).first()
            if (source is None or first is None or source.owner_user_id != owner_user_id
                    or source.site != site or source.channel_id != channel_id):
                raise RavenNativeSourceDenied("mobile message is not available")
            asked = _aware(source.accepted_at)
            if source.question_message_id == message_id:
                cutoff = asked
            elif source.state == "delivered" and source.raven_reply_message_id == message_id and source.answer_content:
                cutoff = max(_aware(source.completed_at) if source.completed_at else asked + timedelta(microseconds=1),
                             asked + timedelta(microseconds=1))
            else:
                raise RavenNativeSourceDenied("mobile message is not available")
            cutoff_db = cutoff.replace(tzinfo=None)
            questions = session.scalars(select(RagChatJob).where(
                *conditions, RagChatJob.accepted_at <= cutoff_db, func.length(RagChatJob.question) > 0,
            ).order_by(RagChatJob.accepted_at.desc(), RagChatJob.question_message_id.desc()).limit(limit)).all()
            answers = session.scalars(select(RagChatJob).where(
                *conditions, RagChatJob.state == "delivered", RagChatJob.raven_reply_message_id.is_not(None),
                RagChatJob.answer_content.is_not(None), RagChatJob.accepted_at <= cutoff_db,
                or_(RagChatJob.completed_at <= cutoff_db, RagChatJob.completed_at.is_(None)),
            ).order_by(func.coalesce(RagChatJob.completed_at, RagChatJob.accepted_at).desc(),
                       RagChatJob.raven_reply_message_id.desc()).limit(limit)).all()
            rows = {row.id: row for row in [*questions, *answers, source] if row.owner_user_id == owner_user_id
                    and row.site == site and row.channel_id == channel_id and isinstance(row.question, str)}
            created = _aware(first.accepted_at)
            candidates: list[RavenNativeSourceCandidate] = []
            for row in rows.values():
                at = _aware(row.accepted_at)
                candidates.append(self._candidate(owner_user_id, channel_id, created, row.question_message_id,
                                                  row.question, at, "user", row.source_revision))
                if row.state == "delivered" and row.raven_reply_message_id and row.answer_content:
                    answered = max(_aware(row.completed_at) if row.completed_at else at + timedelta(microseconds=1),
                                   at + timedelta(microseconds=1))
                    candidates.append(self._candidate(owner_user_id, channel_id, created, row.raven_reply_message_id,
                                                      row.answer_content, answered, "assistant", 0))
        candidates.sort(key=lambda item: (item.message_created_at, item.message_id))
        return [replace(item, channel_last_activity_at=max(cutoff, item.message_created_at)) for item in candidates]

    @staticmethod
    def _candidate(
        owner: str, channel: str, created: datetime, message_id: str, content: str, at: datetime, role: Role,
        revision: int,
    ) -> RavenNativeSourceCandidate:
        return RavenNativeSourceCandidate(
            owner_user_id=owner, assigned_bot_id=MOBILE_ASSISTANT_BOT_ID, conversation_channel_id=channel,
            message_channel_id=channel, source_title=None, channel_created_at=created,
            channel_last_activity_at=at, message_id=message_id, content=content,
            content_type=_content_type(content) if role == "user" else "plain",
            message_created_at=at, role=role, source_revision=revision,
        )

    def _verified(self, access: StudentAccessContext, channel_id: str, candidate: RavenNativeSourceCandidate) -> VerifiedRavenSource:
        return self._adapter.verify_candidate(
            access=access, channel_id=channel_id, message_id=candidate.message_id, candidate=candidate
        )

    def history_through_source(
        self, *, access: StudentAccessContext, channel_id: str, message_id: str, limit: int,
        expected_final_role: Role = "user",
    ) -> tuple[VerifiedRavenSource, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise RavenNativeSourceDenied("mobile history source is not available")
        candidates = self._read_candidates(owner_user_id=access.user_id, site=self._adapter.site,
                                           channel_id=channel_id, message_id=message_id, limit=limit)
        index = next(
            (position for position, item in enumerate(candidates)
             if item.message_id == message_id and item.role == expected_final_role),
            None,
        )
        if index is None or isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise RavenNativeSourceDenied("mobile history source is not available")
        # Like Raven's history (Text rows only, B1), an earlier image-only
        # question is not a history message; only the question being answered
        # may be one.  Its reply stays.
        earlier = [item for item in candidates[:index] if item.content_type != "image_only"]
        window = [*earlier, candidates[index]][-limit:]
        return tuple(self._verified(access, channel_id, item) for item in window)

    def resolve_verified_message(
        self, *, access: StudentAccessContext, channel_id: str, message_id: str, expected_role: Role,
    ) -> VerifiedRavenSource:
        return self._adapter.resolve(
            access=access, channel_id=channel_id, message_id=message_id, expected_role=expected_role
        )

    def list_page(self, **_: Any) -> Any:
        # Raven's paged reader backs the browser chat routes; a mobile
        # conversation is read through ``/v1/assistant/turns`` instead.
        raise RavenNativeSourceDenied("a mobile conversation has no Raven page")


class MobileChannelHistoryRouter:
    """Mobile channels to ``MobileTurnHistory``, every other channel to the Raven reader."""

    def __init__(self, *, raven: Any, mobile: MobileTurnHistory) -> None:
        self._raven = raven
        self._mobile = mobile

    def _for(self, channel_id: object) -> Any:
        return self._mobile if is_mobile_channel(channel_id) else self._raven

    def history_through_source(self, *, channel_id: str, **arguments: Any) -> Any:
        return self._for(channel_id).history_through_source(channel_id=channel_id, **arguments)

    def resolve_verified_message(self, *, channel_id: str, **arguments: Any) -> Any:
        return self._for(channel_id).resolve_verified_message(channel_id=channel_id, **arguments)

    def list_page(self, *, channel_id: str, **arguments: Any) -> Any:
        return self._for(channel_id).list_page(channel_id=channel_id, **arguments)

    def __getattr__(self, name: str) -> Any:
        # Anything else the Raven reader offers (``get_conversation``) is Raven's.
        return getattr(self._raven, name)


class MobileChannelDeliveryRouter:
    """``DeliveryPort``: a mobile job to ``MobileStoredDelivery``, any other to Raven."""

    def __init__(self, raven: DeliveryPort, *, mobile: DeliveryPort | None = None) -> None:
        self._raven = raven
        self._mobile = mobile if mobile is not None else MobileStoredDelivery()

    @property
    def assigns_reply_names(self) -> bool:
        return getattr(self._raven, "assigns_reply_names", False) is True

    async def deliver(self, payload: RavenDeliveryCallback) -> RavenDeliveryReceipt:
        target = self._mobile if is_mobile_channel(payload.channel_id) else self._raven
        return await target.deliver(payload)

    async def close(self) -> None:
        await self._mobile.close()
        await self._raven.close()
