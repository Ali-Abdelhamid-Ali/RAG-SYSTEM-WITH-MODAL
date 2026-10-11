"""Native conversation activity: bounded UI events and assistant feedback.

``chat_events`` and ``message_feedback`` belong to the ``conversation`` slice.
These writers lived on ``NativeAnalyticsRepository`` until 2026-10-11 (the
user's decision ق-ل) and moved here unchanged apart from their exception names
and one dependency: feedback must still be attached only to a delivered native
answer, and that fact is owned by ``answering`` (``rag_chat_jobs``).  Because
``answering`` already imports ``conversation``, this module cannot import it
back.  It declares the port it needs, ``DeliveredAnswerVerifier``; the
composition root passes ``answering``'s implementation
(``answer_read_model.AnswerReadModel``) to the metadata routes.

Callers pass only resolver-proven ``VerifiedRavenSource`` / conversation
references.  This repository never accepts browser owner, site, channel, or
transcript fields and never derives local Chat/Message UUIDs.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.DB.models.base import normalize_utc, utc_now
from scr.DB.models.chat_event import ChatEvent
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.schemas.conversation_activity import NativeChatEventCreate, NativeMessageFeedbackUpsert
from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef
from scr.DB.validation import validate_access_user_id
from scr.integrations.raven_native_source import (
    VerifiedRavenSource,
    deterministic_native_conversation_state_id,
)
from scr.stores.access import StudentAccessContext

from .memory import ChatMemoryRepository
from .raven_provenance import canonical_raven_provenance_key, validate_native_message

__all__ = [
    "ConversationActivityConflict",
    "ConversationActivityNotFound",
    "ConversationActivityRateLimited",
    "DeliveredAnswerVerifier",
    "NativeConversationActivityRepository",
]


class ConversationActivityNotFound(PermissionError):
    """A verified native source is not an eligible assistant reply."""


class ConversationActivityConflict(ValueError):
    """A native idempotency or immutable provenance binding conflicts."""


class ConversationActivityRateLimited(ValueError):
    """The server-owned native conversation event allowance is exhausted."""


class DeliveredAnswerVerifier(Protocol):
    """Port: prove a Raven reply is a delivered native answer.

    Declared by its consumer.  An implementation locks the answer's durable
    record in the caller's transaction and raises ``PermissionError`` when the
    reply is not a delivered answer whose stored text equals ``content``.
    """

    def require_delivered_answer(self, *, answer: RavenMessageRef, content: str) -> object:
        ...


class NativeConversationActivityRepository:
    """Write native UI events and feedback under exact Raven provenance.  Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_event(
        self, *, reference: RavenConversationRef, payload: NativeChatEventCreate
    ) -> tuple[str, UUID]:
        """Store one server-bucketed native event without an ID-bypass path.

        The primary event ID makes an old browser replay idempotent forever.
        The provenance key instead represents the server-owned 15-second
        allowance, so fresh event IDs cannot inflate activity within one
        owner/site/channel/session/type bucket.
        """
        now = utc_now()
        bucket = now.replace(second=(now.second // 15) * 15, microsecond=0)
        self._lock_native_conversation_bucket(reference=reference, bucket=bucket)
        prior_by_id = self._session.get(ChatEvent, payload.event_id, with_for_update=True)
        if prior_by_id is not None:
            self._assert_same_event(prior_by_id, reference=reference, payload=payload)
            return "deduplicated", prior_by_id.id

        key = canonical_raven_provenance_key(
            record_type="native_event_bucket",
            values=(
                reference.owner_user_id,
                reference.site,
                reference.channel_id,
                str(payload.ui_session_id),
                payload.event_type,
                bucket.isoformat(),
            ),
        )
        winner = self._session.scalar(
            select(ChatEvent)
            .where(ChatEvent.raven_provenance_key == key)
            .with_for_update()
        )
        if winner is not None:
            self._assert_same_bucket(winner, reference=reference, payload=payload, bucket=bucket)
            return "deduplicated", winner.id

        self._assert_native_event_capacity(reference=reference, bucket=bucket)
        event = ChatEvent(
            id=payload.event_id,
            chat_id=None,
            raven_owner_user_id=reference.owner_user_id,
            raven_site=reference.site,
            raven_channel_id=reference.channel_id,
            raven_provenance_key=key,
            ui_session_id=payload.ui_session_id,
            event_type=payload.event_type,
            bucket_started_at=bucket,
            received_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(event)
                self._session.flush()
            return "recorded", event.id
        except IntegrityError:
            # A concurrent insert can win either the primary-ID replay race or
            # the native server-bucket key.  Reload the winner and prove it is
            # compatible instead of exposing an IntegrityError as HTTP 500.
            prior_by_id = self._session.get(ChatEvent, payload.event_id, with_for_update=True)
            if prior_by_id is not None:
                self._assert_same_event(prior_by_id, reference=reference, payload=payload)
                return "deduplicated", prior_by_id.id
            winner = self._session.scalar(
                select(ChatEvent)
                .where(ChatEvent.raven_provenance_key == key)
                .with_for_update()
            )
            if winner is None:
                raise
            self._assert_same_bucket(winner, reference=reference, payload=payload, bucket=bucket)
            return "deduplicated", winner.id

    def set_feedback(
        self,
        *,
        source: VerifiedRavenSource,
        payload: NativeMessageFeedbackUpsert,
        delivered_answers: DeliveredAnswerVerifier,
    ) -> MessageFeedback | None:
        """Set or clear one native assistant feedback row.

        A clear is idempotent.  Concurrent non-empty updates resolve to the
        later transaction after the unique native-answer key is reloaded; a
        conflicting provenance key is never silently repurposed.  Only a reply
        that ``delivered_answers`` proves is a delivered native answer can
        carry feedback; that check locks the answer's job row in this
        transaction.
        """
        reference = self._assistant_reference(source)
        delivered_answers.require_delivered_answer(answer=reference, content=source.content)
        key = canonical_raven_provenance_key(
            record_type="native_feedback",
            values=(reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, "feedback"),
        )
        validate_native_message(
            reference=reference, provenance_key=key, record_type="native_feedback", identity="feedback"
        )
        existing = self._session.scalar(
            select(MessageFeedback).where(MessageFeedback.raven_provenance_key == key).with_for_update()
        )
        if self._feedback_is_empty(payload):
            if existing is not None:
                self._assert_same_feedback(existing, reference=reference)
                self._session.delete(existing)
            return None
        if existing is None:
            candidate = MessageFeedback(
                chat_id=None,
                message_id=None,
                raven_owner_user_id=reference.owner_user_id,
                raven_site=reference.site,
                raven_channel_id=reference.channel_id,
                raven_message_id=reference.message_id,
                raven_provenance_key=key,
            )
            try:
                with self._session.begin_nested():
                    self._session.add(candidate)
                    self._session.flush()
                existing = candidate
            except IntegrityError:
                existing = self._session.scalar(
                    select(MessageFeedback)
                    .where(MessageFeedback.raven_provenance_key == key)
                    .with_for_update()
                )
                if existing is None:
                    raise
        self._assert_same_feedback(existing, reference=reference)
        existing.feedback = payload.feedback
        existing.reason_code = payload.reason_code
        existing.detail = payload.detail
        existing.suggested_answer = payload.suggested_answer
        return existing

    def _lock_native_conversation_bucket(
        self, *, reference: RavenConversationRef, bucket
    ) -> None:
        """Serialize the short native allowance on A's typed state row.

        A first UI open creates the same deterministic ``conversation_state``
        through A's validated repository port.  The subsequent row lock makes
        the count-and-insert check atomic without a process-local limiter or a
        new database table.
        """
        access = StudentAccessContext(
            user_id=reference.owner_user_id,
            role="student",
            course_offering_ids=(),
        )
        state = ChatMemoryRepository(self._session).ensure_native_conversation_state_locked(
            access=access,
            state_id=deterministic_native_conversation_state_id(reference.site, reference.channel_id),
            site=reference.site,
            channel_id=reference.channel_id,
        )
        if state is None:
            raise ConversationActivityConflict("native conversation state is unavailable")

    def _assert_native_event_capacity(self, *, reference: RavenConversationRef, bucket) -> None:
        count = self._session.scalar(
            select(func.count())
            .select_from(ChatEvent)
            .where(
                ChatEvent.chat_id.is_(None),
                ChatEvent.raven_owner_user_id == reference.owner_user_id,
                ChatEvent.raven_site == reference.site,
                ChatEvent.raven_channel_id == reference.channel_id,
                ChatEvent.bucket_started_at == normalize_utc(bucket),
            )
        )
        if int(count or 0) >= 8:
            raise ConversationActivityRateLimited("native event bucket is full")

    @staticmethod
    def _assert_same_feedback(feedback: MessageFeedback, *, reference: RavenMessageRef) -> None:
        if (
            feedback.chat_id is not None
            or feedback.message_id is not None
            or (feedback.raven_owner_user_id, feedback.raven_site, feedback.raven_channel_id, feedback.raven_message_id)
            != (reference.owner_user_id, reference.site, reference.channel_id, reference.message_id)
        ):
            raise ConversationActivityConflict("native feedback provenance conflicts")

    @staticmethod
    def _feedback_is_empty(payload: NativeMessageFeedbackUpsert) -> bool:
        return all(value is None for value in (payload.feedback, payload.reason_code, payload.detail, payload.suggested_answer))

    @staticmethod
    def _conversation_reference(source: VerifiedRavenSource) -> RavenConversationRef:
        return RavenConversationRef(
            owner_user_id=validate_access_user_id(source.owner_user_id),
            site=source.site,
            channel_id=source.conversation_channel_id,
        )

    def _assistant_reference(self, source: VerifiedRavenSource) -> RavenMessageRef:
        if source.role != "assistant":
            raise ConversationActivityNotFound("native feedback source is not a verified assistant source")
        return RavenMessageRef(**self._conversation_reference(source).model_dump(), message_id=source.message_id)

    @staticmethod
    def _assert_same_event(event: ChatEvent, *, reference: RavenConversationRef, payload: NativeChatEventCreate) -> None:
        if (
            event.chat_id is not None
            or (event.raven_owner_user_id, event.raven_site, event.raven_channel_id,
                event.ui_session_id, event.event_type)
            != (reference.owner_user_id, reference.site, reference.channel_id,
                payload.ui_session_id, payload.event_type)
        ):
            raise ConversationActivityConflict("native event identifier conflicts with immutable data")

    @staticmethod
    def _assert_same_bucket(
        event: ChatEvent, *, reference: RavenConversationRef, payload: NativeChatEventCreate, bucket
    ) -> None:
        if (
            event.chat_id is not None
            or (event.raven_owner_user_id, event.raven_site, event.raven_channel_id,
                event.ui_session_id, event.event_type, normalize_utc(event.bucket_started_at))
            != (reference.owner_user_id, reference.site, reference.channel_id,
                payload.ui_session_id, payload.event_type, normalize_utc(bucket))
        ):
            raise ConversationActivityConflict("native event bucket conflicts with immutable data")
