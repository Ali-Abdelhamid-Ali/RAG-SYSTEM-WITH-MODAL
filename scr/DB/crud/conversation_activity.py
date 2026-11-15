"""Native conversation activity: bounded UI events and assistant feedback.

``message_feedback`` belongs to the ``conversation`` slice.  Feedback must be
attached only to a delivered native answer, and that fact is owned by
``answering`` (``rag_chat_jobs``).  Because ``answering`` already imports
``conversation``, this module cannot import it back.  It declares the port it
needs, ``DeliveredAnswerVerifier``; the composition root passes
``answering``'s implementation (``answer_read_model.AnswerReadModel``) to the
metadata routes.

UI events are no longer stored (M8.2, 2026-10-12)
------------------------------------------------
``chat_events`` was a pure logging table.  The owner's decision ("نشيل جداول
التسجيل البحت بس") dropped it; activity is observed through the route's
structured ``metadata_event`` stage event and LangSmith instead.  An event
still does the two things the product depends on: it creates the
conversation's typed ``conversation_state`` row when absent (a rename is a
404 until that row exists), and a committed ``open`` wakes the model.

The replay and rate rules that the table's unique keys used to enforce are now
kept by ``NativeConversationEventLedger``: a bounded, **process-local** memory
with exactly the same rules and the same answers (200 ``recorded`` /
``deduplicated``, 409 for a reused event id with different data, 429 once a
15-second bucket holds eight distinct allowances).  It is not shared between
API processes and does not survive a restart, so its guarantee is weaker than
the old unique index: a replay that reaches another process, or arrives after
eviction or a restart, is answered ``recorded`` again (and can wake the model
once more, which the wake-on-open cooldown already bounds).  Nothing durable
depends on an event any more, so that is the accepted cost.

Callers pass only resolver-proven ``VerifiedRavenSource`` / conversation
references.  This repository never accepts browser owner, site, channel, or
transcript fields and never derives local Chat/Message UUIDs.
"""

from __future__ import annotations

import json
from hashlib import sha256

from .student_feedback_events import enqueue_feedback

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
import threading
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.DB.models.base import utc_now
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
    "NATIVE_EVENT_BUCKET_CAPACITY",
    "NATIVE_EVENT_BUCKET_SECONDS",
    "NativeConversationActivityRepository",
    "NativeConversationEventLedger",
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

    def advance_native_feedback_cursor(self, *, binding: object, revision: int | None, digest: str) -> dict:
        ...


#: One allowance per owner/site/channel/session/type per bucket, at most
#: this many distinct allowances per owner/site/channel per bucket.
NATIVE_EVENT_BUCKET_SECONDS = 15
NATIVE_EVENT_BUCKET_CAPACITY = 8
_DEFAULT_LEDGER_ENTRIES = 16_384


@dataclass(frozen=True, slots=True)
class _AdmittedEvent:
    event_id: UUID
    conversation: tuple[str, str, str]
    ui_session_id: UUID
    event_type: str
    bucket: datetime


class NativeConversationEventLedger:
    """Bounded, process-local replay and rate memory for native UI events.

    Replaces the unique keys of the dropped ``chat_events`` table with the
    same rules (see the module docstring for what it no longer guarantees).
    Thread-safe; it never blocks on I/O and never raises except the two
    domain refusals.  Oldest entries are evicted first.
    """

    def __init__(self, *, max_entries: int = _DEFAULT_LEDGER_ENTRIES) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 1:
            raise ValueError("event ledger capacity must be a positive integer")
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._by_id: OrderedDict[UUID, _AdmittedEvent] = OrderedDict()
        self._by_allowance: OrderedDict[tuple[object, ...], _AdmittedEvent] = OrderedDict()
        self._bucket_counts: dict[tuple[object, ...], int] = {}

    def __len__(self) -> int:
        return len(self._by_id)

    def admit(
        self, *, reference: RavenConversationRef, payload: NativeChatEventCreate, bucket: datetime
    ) -> tuple[str, UUID]:
        """Return ``("recorded"|"deduplicated", event id)`` or refuse."""

        conversation = (reference.owner_user_id, reference.site, reference.channel_id)
        allowance = (*conversation, payload.ui_session_id, payload.event_type, bucket)
        with self._lock:
            prior = self._by_id.get(payload.event_id)
            if prior is not None:
                if (prior.conversation, prior.ui_session_id, prior.event_type) != (
                    conversation, payload.ui_session_id, payload.event_type
                ):
                    raise ConversationActivityConflict("native event identifier conflicts with immutable data")
                return "deduplicated", prior.event_id
            winner = self._by_allowance.get(allowance)
            if winner is not None:
                return "deduplicated", winner.event_id
            bucket_key = (*conversation, bucket)
            if self._bucket_counts.get(bucket_key, 0) >= NATIVE_EVENT_BUCKET_CAPACITY:
                raise ConversationActivityRateLimited("native event bucket is full")
            admitted = _AdmittedEvent(
                event_id=payload.event_id, conversation=conversation,
                ui_session_id=payload.ui_session_id, event_type=payload.event_type, bucket=bucket,
            )
            self._by_id[payload.event_id] = admitted
            self._by_allowance[allowance] = admitted
            self._bucket_counts[bucket_key] = self._bucket_counts.get(bucket_key, 0) + 1
            while len(self._by_id) > self._max_entries:
                self._evict_oldest()
            return "recorded", payload.event_id

    def forget(self, event_id: UUID) -> None:
        """Undo one admission whose surrounding transaction did not commit."""

        with self._lock:
            admitted = self._by_id.get(event_id)
            if admitted is not None:
                self._remove(admitted)

    def _evict_oldest(self) -> None:
        _, admitted = next(iter(self._by_id.items()))
        self._remove(admitted)

    def _remove(self, admitted: _AdmittedEvent) -> None:
        self._by_id.pop(admitted.event_id, None)
        allowance = (*admitted.conversation, admitted.ui_session_id, admitted.event_type, admitted.bucket)
        if self._by_allowance.get(allowance) is admitted:
            del self._by_allowance[allowance]
        bucket_key = (*admitted.conversation, admitted.bucket)
        remaining = self._bucket_counts.get(bucket_key, 0) - 1
        if remaining > 0:
            self._bucket_counts[bucket_key] = remaining
        else:
            self._bucket_counts.pop(bucket_key, None)


class NativeConversationActivityRepository:
    """Write native UI events and feedback under exact Raven provenance.  Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_event(
        self,
        *,
        reference: RavenConversationRef,
        payload: NativeChatEventCreate,
        ledger: NativeConversationEventLedger,
        identity_epoch: str | None = None,
    ) -> tuple[str, UUID]:
        """Admit one server-bucketed native event; store nothing about it.

        The conversation's typed ``conversation_state`` row is created when
        absent and held locked for this transaction, exactly as before.  The
        replay/rate decision is the process-local ``ledger``'s.  The caller
        must ``ledger.forget`` the event id if the transaction does not
        commit.
        """
        now = utc_now()
        bucket = now.replace(
            second=(now.second // NATIVE_EVENT_BUCKET_SECONDS) * NATIVE_EVENT_BUCKET_SECONDS, microsecond=0
        )
        self._lock_native_conversation_bucket(reference=reference, bucket=bucket, identity_epoch=identity_epoch)
        return ledger.admit(reference=reference, payload=payload, bucket=bucket)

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
        binding = delivered_answers.require_delivered_answer(answer=reference, content=source.content)
        revision=payload.native_source_revision
        # Retain the historical rating-only digest for identical native
        # reaction retries. Rich feedback binds every optional field so the
        # same revision cannot silently overwrite a different correction.
        values = [reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, payload.feedback]
        rich = [payload.reason_code, payload.detail, payload.suggested_answer]
        if any(value is not None for value in rich):
            values.extend(rich)
        digest = sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        try:cursor=delivered_answers.advance_native_feedback_cursor(binding=binding,revision=revision,digest=digest)
        except ValueError as exc:raise ConversationActivityConflict('native feedback source cursor conflicts')from exc
        acknowledgement=None if revision is None else {'status':'updated','native_source_revision':revision,'current_revision':cursor['current_revision'],'native_source_status':cursor['status']}
        if cursor['status']in ('stale','duplicate'):return acknowledgement
        # Enqueue in this same transaction even when API trace export is off.
        enqueue_feedback(self._session, binding=binding, rating=payload.feedback)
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
            return acknowledgement if acknowledgement is not None else None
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
        return acknowledgement if acknowledgement is not None else existing

    def _lock_native_conversation_bucket(
        self, *, reference: RavenConversationRef, bucket, identity_epoch: str | None = None
    ) -> None:
        """Create the conversation's typed state row if absent, then lock it.

        A first UI open creates the deterministic ``conversation_state``
        through the memory repository's validated port.  The row lock
        serializes concurrent events of one conversation for this short
        transaction.
        """
        access = StudentAccessContext(
            user_id=reference.owner_user_id,
            role="student",
            course_offering_ids=(), identity_epoch=identity_epoch,
        )
        state = ChatMemoryRepository(self._session).ensure_native_conversation_state_locked(
            access=access,
            state_id=deterministic_native_conversation_state_id(reference.site, reference.channel_id),
            site=reference.site,
            channel_id=reference.channel_id,
        )
        if state is None:
            raise ConversationActivityConflict("native conversation state is unavailable")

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
