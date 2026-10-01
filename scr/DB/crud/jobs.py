"""Fenced, short-transaction durable work ledger for Raven chat jobs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
import hashlib
import json
import re
import sys
from uuid import UUID

from sqlalchemy import Engine, and_, exists, func, or_, select, text, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from scr.stores.access.backend_client import StudentAccessContext

from ..models.base import normalize_utc, utc_now
from ..models.chat import Chat
from ..models.messages import Message
from ..models.rag_chat_job import RagChatJob
from ..models.user_memory_fact import UserMemoryFact
from ..validation import (
    MAX_TEXT_BYTES,
    VALID_RAG_CHAT_JOB_KINDS,
    validate_access_user_id,
    validate_job_failure_kind,
    validate_job_site,
    validate_job_source_identifier,
    validate_text_content,
    validate_uuid,
)
from .chat import ChatNotFound
from .raven_provenance import canonical_raven_provenance_key


class JobConflict(ValueError):
    """A deterministic job identity was replayed with changed immutable data."""


class JobLeaseLost(RuntimeError):
    """A worker tried to update a job after its fencing lease was lost."""


class JobQueueFull(RuntimeError):
    """Durable acceptance was rejected before a job row was created."""


class PreDispatchRescheduleResult(str, Enum):
    """The durable outcome of a known no-provider-send retry decision."""

    REQUEUED = "requeued"
    EXHAUSTED = "exhausted"


@dataclass(frozen=True)
class ClaimedRagChatJob:
    """Scalar work snapshot safe to use after the short claiming transaction."""

    id: UUID
    kind: str
    owner_user_id: str
    site: str
    channel_id: str
    question_message_id: str
    source_revision: int
    question: str | None
    question_digest: str | None
    request_id: str | None
    trace_id: str | None
    traceparent: str | None
    chat_id: UUID | None
    reply_message_id: UUID | None
    state: str
    attempts: int
    pre_dispatch_retry_count: int
    first_pre_dispatch_at: datetime | None
    lease_fence: int
    lease_expires_at: datetime
    accepted_at: datetime
    summary_coalesce_version: int


@dataclass(frozen=True)
class OwnedAnswerJobStatus:
    """Safe status projection for the S2S Raven bridge; no prompt or reply."""

    id: UUID
    state: str
    failure_kind: str | None
    updated_at: datetime


@dataclass(frozen=True)
class PreparedRagAnswerSource:
    """Fenced source/reply snapshot for one ordered Raven answer attempt."""

    existing_reply: str | None
    memory: object | None


@dataclass(frozen=True)
class NativeAnswerContext:
    """Callback-confirmed native answer binding safe for summary scheduling."""

    job_id: UUID
    owner_user_id: str
    site: str
    channel_id: str
    question_message_id: str
    source_revision: int
    question: str
    raven_reply_message_id: str


def _now(value: datetime | None) -> datetime:
    return utc_now() if value is None else value


def _lease_deadline(*, now: datetime, lease_seconds: float) -> datetime:
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
        raise ValueError("lease_seconds must be a positive number")
    if not 1 <= lease_seconds <= 3_600:
        raise ValueError("lease_seconds must be between 1 and 3600")
    return now + timedelta(seconds=lease_seconds)


def _delay_deadline(*, now: datetime, delay_seconds: float) -> datetime:
    if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, (int, float)):
        raise ValueError("delay_seconds must be a non-negative number")
    if not 0 <= delay_seconds <= 3_600:
        raise ValueError("delay_seconds must be between 0 and 3600")
    return now + timedelta(seconds=delay_seconds)


def _source_revision(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise ValueError("source_revision must be a non-negative 32-bit integer")
    return value


_CORRELATION_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")


def _durable_correlation(
    *, request_id: str | None, trace_id: str | None, traceparent: str | None
) -> tuple[str | None, str | None, str | None]:
    """Validate server-established opaque lineage before it reaches the ledger."""

    values = (request_id, trace_id, traceparent)
    if any(value is not None for value in values) and not all(value is not None for value in values):
        raise ValueError("durable correlation fields must be present together")
    if request_id is not None:
        try:
            if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ValueError("request_id is not a server UUID") from None
    if trace_id is not None and (
        not isinstance(trace_id, str) or not _CORRELATION_TRACE_ID.fullmatch(trace_id)
    ):
        raise ValueError("trace_id is not a bounded trace identifier")
    from scr.observability import validate_traceparent

    if traceparent is not None and validate_traceparent(traceparent) != traceparent:
        raise ValueError("traceparent is not a valid W3C trace context")
    if traceparent is not None and trace_id is not None and traceparent.split("-", 3)[1] != trace_id:
        raise ValueError("trace_id does not match traceparent")
    return request_id, trace_id, traceparent


def _pre_dispatch_budget(
    *, max_provider_rejections: int, max_pre_dispatch_elapsed_seconds: float
) -> tuple[int, float]:
    if isinstance(max_provider_rejections, bool) or not isinstance(max_provider_rejections, int):
        raise ValueError("max_provider_rejections must be a positive integer")
    if not 1 <= max_provider_rejections <= 100:
        raise ValueError("max_provider_rejections must be between 1 and 100")
    if isinstance(max_pre_dispatch_elapsed_seconds, bool) or not isinstance(
        max_pre_dispatch_elapsed_seconds, (int, float)
    ):
        raise ValueError("max_pre_dispatch_elapsed_seconds must be a positive number")
    if not 1 <= max_pre_dispatch_elapsed_seconds <= 86_400:
        raise ValueError("max_pre_dispatch_elapsed_seconds must be between 1 and 86400")
    return max_provider_rejections, float(max_pre_dispatch_elapsed_seconds)


def _pre_dispatch_elapsed_exhausted(
    *, job: RagChatJob, now: datetime, max_pre_dispatch_elapsed_seconds: float
) -> bool:
    first = job.first_pre_dispatch_at
    if first is None:
        return False
    return (now - first).total_seconds() >= max_pre_dispatch_elapsed_seconds


class RagChatJobRepository:
    """Durably accept and fence work without holding a DB session for I/O.

    A worker must first call :meth:`reconcile_persisted_answer` for an answer
    job, then lease it, and mark generation started immediately before its
    outbound request.  An expired generating job is quarantined as uncertain,
    never silently returned to pending work.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    @staticmethod
    def job_key_for(
        *, kind: str, site: str, channel_id: str, question_message_id: str, source_revision: int = 0
    ) -> str:
        """Stable opaque key for collision checks; Raven owns the UUID5 job ID."""

        if kind not in VALID_RAG_CHAT_JOB_KINDS:
            raise ValueError("job kind is invalid")
        revision = _source_revision(source_revision)
        payload = json.dumps(
            (
                ["rag-chat-job-key-v1", kind, site, channel_id, question_message_id]
                if revision == 0
                else ["rag-chat-job-key-v2", kind, site, channel_id, question_message_id, revision]
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def accept_answer_in_transaction(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str,
        chat_id: UUID,
        reply_message_id: UUID,
        global_queue_limit: int,
        owner_queue_limit: int,
    ) -> RagChatJob:
        """Accept under the coordinator's already-held advisory locks only."""

        fields = self._answer_fields(
            access=access,
            site=site,
            channel_id=channel_id,
            question_message_id=question_message_id,
            source_revision=source_revision,
            question=question,
            chat_id=chat_id,
            reply_message_id=reply_message_id,
        )
        # Existing chats are locked before their ledger row.  Answer
        # publication and auxiliary completion use this same Chat -> Job
        # order, avoiding an inversion with an active summary/title worker.
        existing_chat = self._session.scalar(select(Chat).where(Chat.id == chat_id).with_for_update())
        if existing_chat is not None and existing_chat.user_id != access.user_id:
            raise ChatNotFound("chat is not accessible to this user")
        existing = self._find_matching_job(job_id=job_id, **fields)
        if existing is not None:
            # A replay never recreates an owner-deleted chat/source.
            return existing
        job = self._accept(
            access=access,
            job_id=job_id,
            kind="answer",
            site=site,
            channel_id=channel_id,
            question_message_id=question_message_id,
            source_revision=source_revision,
            question=question,
            chat_id=chat_id,
            reply_message_id=reply_message_id,
            queue_limits=(global_queue_limit, owner_queue_limit),
        )
        self._create_chat_for_new_job(
            access=access,
            chat_id=chat_id,
        )
        return job

    def accept_generation_job(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        kind: str,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str | None,
        chat_id: UUID,
    ) -> RagChatJob:
        """Accept a title/summary task tied to an already-authorized chat."""

        if kind not in {"title", "summary"}:
            raise ValueError("generation job kind must be title or summary")
        return self._accept(
            access=access,
            job_id=job_id,
            kind=kind,
            site=site,
            channel_id=channel_id,
            question_message_id=question_message_id,
            source_revision=source_revision,
            question=question,
            chat_id=chat_id,
            reply_message_id=None,
            queue_limits=None,
        )

    def accept_native_answer_in_transaction(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str,
        question_digest: str,
        raven_reply_message_id: str | None,
        global_queue_limit: int,
        owner_queue_limit: int,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        """Accept a verified native source without creating Chat or Message rows."""

        validate_access_user_id(access.user_id)
        validate_uuid(job_id, "job_id")
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        request_id, trace_id, traceparent = _durable_correlation(
            request_id=request_id, trace_id=trace_id, traceparent=traceparent
        )
        if raven_reply_message_id is not None:
            raven_reply_message_id = validate_job_source_identifier(
                raven_reply_message_id, "raven_reply_message_id"
            )
        validate_text_content(question)
        if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("question exceeds the MariaDB TEXT byte limit")
        expected_digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
        if question_digest != expected_digest:
            raise JobConflict("native question digest does not match the exact source")
        fields = {
            "owner_user_id": access.user_id,
            "kind": "answer",
            "site": site,
            "channel_id": channel_id,
            "question_message_id": question_message_id,
            "source_revision": source_revision,
            "question": question,
            "question_digest": question_digest,
            "chat_id": None,
            "reply_message_id": None,
            "job_key": self.job_key_for(
                kind="answer", site=site, channel_id=channel_id, question_message_id=question_message_id,
                source_revision=source_revision,
            ),
        }
        existing = self._find_matching_job(job_id=job_id, **fields)
        if existing is not None:
            if raven_reply_message_id is not None and existing.raven_reply_message_id not in {None, raven_reply_message_id}:
                raise JobConflict("native reply identifier is already bound to different data")
            return existing
        self._assert_acceptance_capacity(
            owner_user_id=access.user_id, global_limit=global_queue_limit, owner_limit=owner_queue_limit
        )
        job = self._insert_or_recover_job(
            job_id=job_id,
            **fields,
            raven_reply_message_id=raven_reply_message_id,
            request_id=request_id,
            trace_id=trace_id,
            traceparent=traceparent,
        )
        if raven_reply_message_id is not None and job.raven_reply_message_id not in {None, raven_reply_message_id}:
            raise JobConflict("native reply identifier is already bound to different data")
        return job

    def persist_native_answer_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        content: str,
    ) -> RagChatJob:
        """Persist a native-only answer under its generating fence exactly once."""

        validate_access_user_id(access.user_id)
        validate_text_content(content)
        if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("answer exceeds the MariaDB TEXT byte limit")
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=utc_now())
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id is not None
            or job.reply_message_id is not None
        ):
            raise JobLeaseLost("native answer job binding is no longer active")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if job.answer_content is not None and (
            job.answer_content != content or job.answer_content_digest != digest
        ):
            raise JobConflict("native answer is already bound to different content")
        job.answer_content = content
        job.answer_content_digest = digest
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = utc_now()
        return job

    def load_native_answer_for_delivery(
        self, *, job_id: UUID, lease_fence: int | None = None
    ) -> str | None:
        job = self._session.get(RagChatJob, job_id)
        if (
            job is None
            or job.kind != "answer"
            or job.chat_id is not None
            or job.answer_content is None
            or job.answer_content_digest != hashlib.sha256(job.answer_content.encode("utf-8")).hexdigest()
            or (lease_fence is not None and job.lease_fence != lease_fence)
        ):
            return None
        return job.answer_content

    def reconcile_native_persisted_answer(
        self, *, job_id: UUID, lease_fence: int | None = None
    ) -> bool:
        """Recover delivery work only from a fenced, already durable native answer."""

        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if job is None or job.chat_id is not None or job.kind != "answer":
            return False
        if lease_fence is not None and job.lease_fence != lease_fence:
            return False
        content = self.load_native_answer_for_delivery(job_id=job_id, lease_fence=lease_fence)
        if content is None:
            return False
        if job.state in {"pending", "processing", "generating", "uncertain"}:
            job.state = "answered"
            job.lease_expires_at = None
            job.failure_kind = None
            job.updated_at = utc_now()
            return True
        return job.state in {"answered", "delivering", "delivered"}

    def record_native_delivery_receipt(
        self, *, job_id: UUID, lease_fence: int, actual_raven_reply_message_id: str
    ) -> RagChatJob:
        """Record only Raven's confirmed reply name and finish delivery."""

        reply_id = validate_job_source_identifier(
            actual_raven_reply_message_id, "actual_raven_reply_message_id"
        )
        job = self._active_lease(
            job_id=job_id, lease_fence=lease_fence, state="delivering", now=utc_now()
        )
        if (
            job.kind != "answer"
            or job.chat_id is not None
            or self.load_native_answer_for_delivery(job_id=job_id) is None
        ):
            raise JobLeaseLost("native delivery binding is no longer active")
        if job.raven_reply_message_id not in {None, reply_id}:
            raise JobConflict("native delivery receipt conflicts with the stored reply")
        now = utc_now()
        job.raven_reply_message_id = reply_id
        job.state = "delivered"
        job.lease_expires_at = None
        job.completed_at = now
        job.updated_at = now
        return job

    def record_native_delivery_receipt_and_enqueue_followups(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        actual_raven_reply_message_id: str,
        summary_job_id: UUID,
        title_job_id: UUID | None = None,
    ) -> RagChatJob:
        """Commit callback receipt and native auxiliary intent in one transaction.

        Summary is always coalesced from the callback-confirmed source. A title
        is accepted only while the conversation state still has its default
        title; ordinary Raven titles use ``title_source=None`` and are skipped.
        """
        job = self.record_native_delivery_receipt(
            job_id=job_id, lease_fence=lease_fence,
            actual_raven_reply_message_id=actual_raven_reply_message_id,
        )
        if job.owner_user_id != validate_access_user_id(access.user_id):
            raise JobLeaseLost("native delivery owner is no longer active")
        self.accept_or_coalesce_native_summary(
            access=access, job_id=summary_job_id, site=job.site, channel_id=job.channel_id,
            question_message_id=job.question_message_id, source_revision=job.source_revision, question=job.question,
            request_id=job.request_id, trace_id=job.trace_id, traceparent=job.traceparent,
        )
        if title_job_id is not None:
            from .memory import ChatMemoryRepository
            state = ChatMemoryRepository(self._session).get_native_conversation_state(
                access=access, site=job.site, channel_id=job.channel_id
            )
            if state is not None and state.title_source == "default":
                self.accept_native_thread_title_intent(
                    access=access, job_id=title_job_id, kind="title", site=job.site,
                    channel_id=job.channel_id, question_message_id=job.question_message_id,
                    source_revision=job.source_revision, question=job.question,
                    request_id=job.request_id, trace_id=job.trace_id, traceparent=job.traceparent,
                )
        return job

    def load_native_answer_context(self, *, job_id: UUID) -> NativeAnswerContext | None:
        """Return auxiliary input only after Raven has confirmed the reply row."""
        validate_uuid(job_id, "job_id")
        job = self._session.get(RagChatJob, job_id)
        if (
            job is None or job.kind != "answer" or job.chat_id is not None
            or job.state != "delivered" or job.question is None
            or job.raven_reply_message_id is None
            or self.load_native_answer_for_delivery(job_id=job_id) is None
        ):
            return None
        return NativeAnswerContext(
            job_id=job.id, owner_user_id=job.owner_user_id, site=job.site, channel_id=job.channel_id,
            question_message_id=job.question_message_id, question=job.question,
            source_revision=job.source_revision,
            raven_reply_message_id=job.raven_reply_message_id,
        )

    def superseded_native_reply_message_ids(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int,
    ) -> frozenset[str]:
        """Return only committed replies superseded by a newer source edit.

        The old Raven messages remain durable and visible to the student.  A
        newly edited source must not feed those prior answers back into its
        own prompt, however, because they answer an earlier revision of the
        same native message.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        revision = _source_revision(source_revision)
        if revision == 0:
            return frozenset()
        rows = self._session.scalars(
            select(RagChatJob.raven_reply_message_id).where(
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.kind == "answer",
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.question_message_id == question_message_id,
                RagChatJob.source_revision < revision,
                RagChatJob.chat_id.is_(None),
                RagChatJob.state == "delivered",
                RagChatJob.raven_reply_message_id.is_not(None),
            )
        )
        return frozenset(value for value in rows if isinstance(value, str))

    def accept_native_generation_job(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        kind: str,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str | None,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        """Accept a native title/summary task with no projection identifiers."""
        if kind not in {"title", "summary"}:
            raise ValueError("native generation job kind must be title or summary")
        return self._accept(
            access=access, job_id=job_id, kind=kind, site=site, channel_id=channel_id,
            question_message_id=question_message_id, source_revision=source_revision, question=question,
            chat_id=None, reply_message_id=None, queue_limits=None,
            request_id=request_id, trace_id=trace_id, traceparent=traceparent,
        )

    def accept_native_thread_title_intent(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        kind: str,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        """Keep the first native title intent for a conversation.

        A title has one deterministic job identity per conversation.  Later
        answers can still need a delivery receipt and summary intent after
        that title job has completed, so they must not replay acceptance with
        their different question text.  An existing job is valid only when it
        has either the current canonical binding or the verified historical
        first-source binding; any other collision remains a conflict.
        """

        if kind != "title":
            raise ValueError("native thread title intent must be a title job")
        validate_access_user_id(access.user_id)
        validate_uuid(job_id, "job_id")
        normalized_site = validate_job_site(site)
        normalized_channel = validate_job_source_identifier(channel_id, "channel_id")
        normalized_question_id = validate_job_source_identifier(question_message_id, "question_message_id")
        normalized_revision = _source_revision(source_revision)
        # The deterministic title-job UUID is conversation scoped.  Its row
        # still retains the actual first verified user source so a worker can
        # fetch trustworthy title context instead of resolving a synthetic
        # ``title:<channel>`` pseudo-message.
        expected_question_id = f"title:{normalized_channel}"
        # Keep the UUID derivation in the trusted Raven contract.  The native
        # store accepts no browser-selected title identity.
        from scr.integrations.raven_job_contract import deterministic_generation_job_id

        if job_id != deterministic_generation_job_id(
            "title", normalized_site, normalized_channel, expected_question_id
        ):
            raise JobConflict("native title identity is not canonical")

        existing = self._session.scalar(
            select(RagChatJob).where(RagChatJob.id == job_id).with_for_update()
        )
        if existing is not None:
            if (
                existing.kind != "title"
                or existing.owner_user_id != access.user_id
                or existing.site != normalized_site
                or existing.channel_id != normalized_channel
                or existing.chat_id is not None
                or existing.reply_message_id is not None
            ):
                raise JobConflict("native title identity is bound to different data")
            expected_existing_key = self.job_key_for(
                kind="title",
                site=normalized_site,
                channel_id=normalized_channel,
                question_message_id=existing.question_message_id,
                source_revision=existing.source_revision,
            )
            canonical_source = (
                existing.question_message_id == expected_question_id
                and existing.source_revision == 0
                and existing.job_key == expected_existing_key
            )
            # Older isolated/native title jobs bound the stable deterministic
            # title UUID to the first verified question ID.  Preserve that
            # immutable binding so a later answer can still commit its receipt
            # and summary; require the original stored question/digest pair so
            # an arbitrary row with the same thread scope cannot qualify.
            historical_source = (
                existing.question is not None
                and existing.job_key == expected_existing_key
                and existing.question_digest
                == hashlib.sha256(existing.question.encode("utf-8")).hexdigest()
            )
            if not canonical_source and not historical_source:
                raise JobConflict("native title identity has no verified source binding")
            return existing

        return self.accept_native_generation_job(
            access=access,
            job_id=job_id,
            kind="title",
            site=normalized_site,
            channel_id=normalized_channel,
            question_message_id=normalized_question_id,
            source_revision=normalized_revision,
            question=question,
            request_id=request_id,
            trace_id=trace_id,
            traceparent=traceparent,
        )

    def accept_or_coalesce_native_summary(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str | None,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        """Keep one active native summary task per verified owner/site/channel."""
        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        state_key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(access.user_id, site, channel_id, "state")
        )
        state = self._session.scalar(
            select(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == state_key,
            )
            .with_for_update()
        )
        if state is None or state.user_id != access.user_id:
            raise ChatNotFound("native conversation state does not exist")
        active = self._session.scalar(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "summary", RagChatJob.chat_id.is_(None),
                RagChatJob.owner_user_id == access.user_id, RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.state.in_({"pending", "processing", "generating"}),
            )
            .order_by(RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .with_for_update().limit(1)
        )
        if active is not None:
            active.summary_coalesce_version += 1
            # A newer delivered answer changes the summary's logical input
            # cycle. Its pre-dispatch budget must not inherit a prior cycle's
            # temporary readiness failure; exact replays never reach here.
            active.pre_dispatch_retry_count = 0
            active.first_pre_dispatch_at = None
            active.updated_at = utc_now()
            return active
        return self.accept_native_generation_job(
            access=access, job_id=job_id, kind="summary", site=site, channel_id=channel_id,
            question_message_id=question_message_id, source_revision=source_revision, question=question,
            request_id=request_id, trace_id=trace_id, traceparent=traceparent,
        )

    def complete_native_title_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        title: str | None,
    ) -> bool:
        """CAS a generated title into native conversation state, then complete."""
        current = utc_now()
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        if job.kind != "title" or job.chat_id is not None or job.owner_user_id != access.user_id:
            raise JobLeaseLost("native title job is no longer active")
        changed = False
        if title is not None:
            from .memory import ChatMemoryRepository
            changed = ChatMemoryRepository(self._session).set_native_title_if_not_manual(
                access=access, site=job.site, channel_id=job.channel_id, title=title, title_source="generated"
            )
        self._complete_auxiliary(job, current)
        return changed

    def complete_native_summary_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        expected_coalesce_version: int,
        expected_version: int,
        expected_watermark_message_id: str | None,
        summary: str,
        summary_token_count: int | None,
        watermark_message_id: str,
    ) -> bool:
        """CAS a native summary and resolve/coalesce its fenced auxiliary job."""
        current = utc_now()
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        if job.kind != "summary" or job.chat_id is not None or job.owner_user_id != access.user_id:
            raise JobLeaseLost("native summary job is no longer active")
        from .memory import ChatMemoryRepository
        updated = ChatMemoryRepository(self._session).compare_and_set_native_summary(
            access=access, site=job.site, channel_id=job.channel_id,
            expected_version=expected_version, expected_watermark_message_id=expected_watermark_message_id,
            summary=summary, summary_token_count=summary_token_count,
            watermark_message_id=watermark_message_id,
        )
        if job.summary_coalesce_version != expected_coalesce_version:
            job.state = "pending"
            job.generation_started_at = None
            job.lease_expires_at = None
            job.available_at = current
            job.failure_kind = None
            job.updated_at = current
            return updated
        self._complete_auxiliary(job, current)
        return updated

    def accept_or_coalesce_summary(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str,
        chat_id: UUID,
    ) -> RagChatJob:
        """Keep at most one active summary job per owned chat.

        The chat row lock serializes acceptance with another answer's
        follow-up transaction.  A running summary is never rewritten with
        untrusted source text; instead its coalesce version records that a
        second pass is required once the current fenced attempt completes.
        """

        validate_access_user_id(access.user_id)
        validate_uuid(chat_id, "chat_id")
        validate_uuid(job_id, "job_id")
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        validate_text_content(question)
        if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("question exceeds the MariaDB TEXT byte limit")

        # A lock on the owned chat makes the absence check and insert atomic
        # without extending a transaction across LLM work.
        chat = self._session.scalar(
            select(Chat)
            .where(Chat.id == chat_id, Chat.user_id == access.user_id)
            .with_for_update()
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this user")
        active = self._session.scalar(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "summary",
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.chat_id == chat_id,
                RagChatJob.state.in_({"pending", "processing", "generating"}),
            )
            .order_by(RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .with_for_update()
            .limit(1)
        )
        if active is not None:
            active.summary_coalesce_version += 1
            active.updated_at = utc_now()
            return active
        return self.accept_generation_job(
            access=access,
            job_id=job_id,
            kind="summary",
            site=site,
            channel_id=channel_id,
            question_message_id=question_message_id,
            source_revision=source_revision,
            question=question,
            chat_id=chat_id,
        )

    def claim_next_generation(
        self,
        *,
        lease_seconds: float,
        now: datetime | None = None,
        native_only: bool | None = False,
    ) -> ClaimedRagChatJob | None:
        """Lease one pending/pre-dispatch-crashed job using a monotonically fenced row."""

        if native_only not in {True, False, None}:
            raise ValueError("native_only must be true, false, or None")
        current = _now(now)
        expires = _lease_deadline(now=current, lease_seconds=lease_seconds)
        recoverable_processing = and_(
            RagChatJob.state == "processing",
            RagChatJob.generation_started_at.is_(None),
            RagChatJob.lease_expires_at.is_not(None),
            RagChatJob.lease_expires_at <= current,
        )
        eligible = or_(
            and_(RagChatJob.state == "pending", RagChatJob.available_at <= current),
            recoverable_processing,
        )
        # Answer work wins over lower-priority title/summary work. A native
        # follow-up must also wait for callback-confirmed delivery of the
        # preceding answer: Raven history cannot include a merely persisted
        # local answer, so starting it sooner would omit conversational
        # context. Legacy projection jobs preserve their prior behavior.
        blocking_answer_states = {"pending", "processing", "generating", "uncertain"}
        # This predicate is intentionally candidate-scoped rather than driven
        # by ``native_only``. Administrative mixed claims must obey the same
        # trusted-history ordering as a native-only worker, while legacy
        # projection candidates retain their former behavior.
        prior = aliased(RagChatJob)
        prior_state_blocks = or_(
            prior.state.in_(blocking_answer_states),
            and_(
                RagChatJob.chat_id.is_(None),
                prior.state.in_({"answered", "delivering"}),
            ),
        )
        prior_answer = exists(
            select(1).where(
                prior.kind == "answer",
                prior.owner_user_id == RagChatJob.owner_user_id,
                prior.site == RagChatJob.site,
                prior.channel_id == RagChatJob.channel_id,
                prior_state_blocks,
                or_(
                    prior.accepted_at < RagChatJob.accepted_at,
                    and_(prior.accepted_at == RagChatJob.accepted_at, prior.id < RagChatJob.id),
                ),
            )
        )
        provenance = (
            RagChatJob.chat_id.is_(None) if native_only is True
            else RagChatJob.chat_id.is_not(None) if native_only is False
            else true()
        )
        job = self._session.scalar(
            select(RagChatJob)
            .where(eligible, provenance, RagChatJob.kind == "answer", ~prior_answer)
            .order_by(RagChatJob.available_at.asc(), RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            job = self._session.scalar(
                select(RagChatJob)
                .where(eligible, provenance, RagChatJob.kind.in_({"title", "summary"}))
                .order_by(RagChatJob.available_at.asc(), RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
                .with_for_update(skip_locked=True)
                .limit(1)
            )
        if job is None:
            return None
        job.state = "processing"
        job.attempts += 1
        if job.first_pre_dispatch_at is None:
            job.first_pre_dispatch_at = current
        job.lease_fence += 1
        job.lease_expires_at = expires
        job.updated_at = current
        job.failure_kind = None
        return self._claimed(job)

    def fail_pre_dispatch_if_budget_exhausted(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        max_pre_dispatch_elapsed_seconds: float,
        now: datetime | None = None,
    ) -> bool:
        """Fence a claim that outlived its no-provider-send elapsed budget.

        The dispatcher calls this immediately after claiming and before any
        source, memory, or Gateway work, allowing it to publish a truthful
        terminal preview rather than silently dropping a stale pending row.
        """

        _, elapsed_budget = _pre_dispatch_budget(
            max_provider_rejections=1,
            max_pre_dispatch_elapsed_seconds=max_pre_dispatch_elapsed_seconds,
        )
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        if not _pre_dispatch_elapsed_exhausted(
            job=job, now=current, max_pre_dispatch_elapsed_seconds=elapsed_budget
        ):
            return False
        self._exhaust_pre_dispatch(job=job, now=current)
        return True

    def get_owned_answer_job(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
    ) -> OwnedAnswerJobStatus | None:
        """Return a minimal status only for this exact owned Raven source."""

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.question_message_id == question_message_id,
                RagChatJob.source_revision == source_revision,
            )
        )
        if job is None:
            return None
        return OwnedAnswerJobStatus(
            id=job.id,
            state=job.state,
            failure_kind=job.failure_kind,
            updated_at=job.updated_at,
        )

    def mark_generation_started(
        self, *, job_id: UUID, lease_fence: int, now: datetime | None = None
    ) -> None:
        """Fence the point after which a lost worker must never regenerate."""

        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=now)
        job.state = "generating"
        job.generation_started_at = _now(now)
        job.updated_at = _now(now)

    def reschedule_known_rejection(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
        max_provider_rejections: int,
        max_pre_dispatch_elapsed_seconds: float,
        now: datetime | None = None,
    ) -> PreDispatchRescheduleResult:
        """Requeue only a confirmed pre-generation admission rejection (429/503)."""

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        return self._reschedule_pre_dispatch_locked(
            job=job,
            now=current,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=max_pre_dispatch_elapsed_seconds,
            clear_generation_started=True,
        )

    def mark_ambiguous_failure(
        self,
        *, job_id: UUID, lease_fence: int, failure_kind: str, now: datetime | None = None
    ) -> None:
        """Quarantine an ambiguous answer attempt from automatic recovery."""

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        job.state = "uncertain"
        job.lease_expires_at = None
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.updated_at = current

    def fail_generation_terminal(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        failure_kind: str,
        now: datetime | None = None,
    ) -> None:
        """Finish a fenced generation whose provider result is conclusively unusable.

        A terminal provider finish such as ``length`` cannot later become a
        valid answer.  Mark it failed without another model call, unlike an
        ambiguous post-dispatch transport outcome.
        """

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.completed_at = current
        job.updated_at = current

    def cancel_uncertain_answer(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        now: datetime | None = None,
    ) -> bool:
        """Acknowledge one owned ambiguous result without ever regenerating it."""

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        job = self._session.scalar(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "answer",
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.question_message_id == question_message_id,
                RagChatJob.source_revision == source_revision,
            )
            .with_for_update()
        )
        if job is None or job.state != "uncertain":
            return False
        current = _now(now)
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = "cancelled"
        job.completed_at = current
        job.updated_at = current
        return True

    def reschedule_pre_dispatch(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
        max_provider_rejections: int,
        max_pre_dispatch_elapsed_seconds: float,
        now: datetime | None = None,
    ) -> PreDispatchRescheduleResult:
        """Retry only work that definitely did not reach a model provider."""

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        return self._reschedule_pre_dispatch_locked(
            job=job,
            now=current,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=max_pre_dispatch_elapsed_seconds,
            clear_generation_started=False,
        )

    @staticmethod
    def _exhaust_pre_dispatch(*, job: RagChatJob, now: datetime) -> None:
        """Terminalize work that is known never to have reached a provider."""

        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = "pre_dispatch_retry_exhausted"
        job.completed_at = now
        job.updated_at = now

    def _reschedule_pre_dispatch_locked(
        self,
        *,
        job: RagChatJob,
        now: datetime,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
        max_provider_rejections: int,
        max_pre_dispatch_elapsed_seconds: float,
        clear_generation_started: bool,
    ) -> PreDispatchRescheduleResult:
        """Apply the bounded no-provider-send retry policy under one lease."""

        if not isinstance(counts_as_provider_rejection, bool):
            raise ValueError("counts_as_provider_rejection must be boolean")
        max_rejections, elapsed_budget = _pre_dispatch_budget(
            max_provider_rejections=max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=max_pre_dispatch_elapsed_seconds,
        )
        # A legacy/partially migrated row may have reached this path before a
        # claim populated the timestamp.  Start its budget at the fenced
        # transition; never infer it from acceptance time.
        if job.first_pre_dispatch_at is None:
            job.first_pre_dispatch_at = now
        if counts_as_provider_rejection:
            job.pre_dispatch_retry_count += 1
        if (
            job.pre_dispatch_retry_count >= max_rejections
            or _pre_dispatch_elapsed_exhausted(
                job=job, now=now, max_pre_dispatch_elapsed_seconds=elapsed_budget
            )
        ):
            self._exhaust_pre_dispatch(job=job, now=now)
            return PreDispatchRescheduleResult.EXHAUSTED
        job.state = "pending"
        if clear_generation_started:
            job.generation_started_at = None
        job.lease_expires_at = None
        job.available_at = _delay_deadline(now=now, delay_seconds=delay_seconds)
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.updated_at = now
        return PreDispatchRescheduleResult.REQUEUED

    def fail_pre_dispatch(
        self,
        *, job_id: UUID, lease_fence: int, failure_kind: str, now: datetime | None = None
    ) -> None:
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.completed_at = current
        job.updated_at = current

    def claim_next_delivery(
        self, *, lease_seconds: float, now: datetime | None = None, native_only: bool | None = False
    ) -> ClaimedRagChatJob | None:
        """Lease persisted-answer delivery only; this never dispatches a model call."""

        if native_only not in {True, False, None}:
            raise ValueError("native_only must be true, false, or None")
        current = _now(now)
        expires = _lease_deadline(now=current, lease_seconds=lease_seconds)
        eligible = or_(
            and_(RagChatJob.state == "answered", RagChatJob.available_at <= current),
            and_(
                RagChatJob.state == "delivering",
                RagChatJob.lease_expires_at.is_not(None),
                RagChatJob.lease_expires_at <= current,
            ),
        )
        provenance = (
            RagChatJob.chat_id.is_(None) if native_only is True
            else RagChatJob.chat_id.is_not(None) if native_only is False
            else true()
        )
        job = self._session.scalar(
            select(RagChatJob)
            .where(eligible, provenance)
            .order_by(RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            return None
        job.state = "delivering"
        job.attempts += 1
        job.lease_fence += 1
        job.lease_expires_at = expires
        job.updated_at = current
        return self._claimed(job)

    def mark_delivered(
        self, *, job_id: UUID, lease_fence: int, now: datetime | None = None
    ) -> None:
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="delivering", now=current)
        job.state = "delivered"
        job.lease_expires_at = None
        job.completed_at = current
        job.updated_at = current

    def complete_generation_job(
        self, *, job_id: UUID, lease_fence: int, now: datetime | None = None
    ) -> None:
        """Finish a fenced title/summary job after its service-side CAS write."""

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        self._complete_auxiliary(job, current)

    def complete_summary_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        expected_coalesce_version: int,
        expected_version: int,
        expected_through_message_id: UUID | None,
        summary: str,
        summary_token_count: int | None,
        through_message_id: UUID,
    ) -> bool:
        """CAS a summary and resolve its fenced job in one transaction.

        A later accepted answer can coalesce while the model is running.  In
        that case the valid CAS result is retained, but the ledger goes back
        to pending for one bounded catch-up pass.
        """

        if isinstance(expected_coalesce_version, bool) or not isinstance(expected_coalesce_version, int):
            raise ValueError("expected_coalesce_version must be an integer")
        current = utc_now()
        chat_id = self._session.scalar(select(RagChatJob.chat_id).where(RagChatJob.id == job_id))
        if chat_id is None:
            raise JobLeaseLost("summary job is no longer active")
        self._locked_owned_chat(access=access, chat_id=chat_id)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        if job.kind != "summary" or job.owner_user_id != access.user_id or job.chat_id is None:
            raise JobLeaseLost("summary job source binding is no longer active")
        from .memory import ChatMemoryRepository

        updated = ChatMemoryRepository(self._session).compare_and_set_summary(
            access=access,
            chat_id=job.chat_id,
            expected_version=expected_version,
            expected_through_message_id=expected_through_message_id,
            summary=summary,
            summary_token_count=summary_token_count,
            through_message_id=through_message_id,
        )
        if job.summary_coalesce_version != expected_coalesce_version:
            job.state = "pending"
            job.generation_started_at = None
            job.lease_expires_at = None
            job.available_at = current
            job.failure_kind = None
            job.updated_at = current
            return updated
        self._complete_auxiliary(job, current)
        return updated

    def complete_title_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        title: str | None,
    ) -> bool:
        """Apply an optional generated title and finish under the same fence."""

        current = utc_now()
        chat_id = self._session.scalar(select(RagChatJob.chat_id).where(RagChatJob.id == job_id))
        if chat_id is None:
            raise JobLeaseLost("title job is no longer active")
        self._locked_owned_chat(access=access, chat_id=chat_id)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        if job.kind != "title" or job.owner_user_id != access.user_id or job.chat_id is None:
            raise JobLeaseLost("title job source binding is no longer active")
        from .chat import ChatRepository

        changed = False
        if title is not None:
            changed = ChatRepository(self._session).set_generated_title_if_default(
                access=access, chat_id=job.chat_id, title=title
            )
        self._complete_auxiliary(job, current)
        return changed

    def reschedule_delivery(
        self,
        *, job_id: UUID, lease_fence: int, delay_seconds: float, failure_kind: str, now: datetime | None = None
    ) -> None:
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="delivering", now=current)
        job.state = "answered"
        job.lease_expires_at = None
        job.available_at = _delay_deadline(now=current, delay_seconds=delay_seconds)
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.updated_at = current

    def fail_delivery_terminal(
        self,
        *, job_id: UUID, lease_fence: int, failure_kind: str, now: datetime | None = None
    ) -> None:
        """Finish delivery without retrying or re-generating (for stale source)."""

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="delivering", now=current)
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = validate_job_failure_kind(failure_kind)
        job.completed_at = current
        job.updated_at = current

    def renew_lease(
        self, *, job_id: UUID, lease_fence: int, lease_seconds: float, now: datetime | None = None
    ) -> None:
        current = _now(now)
        validate_uuid(job_id, "job_id")
        if lease_fence <= 0:
            raise ValueError("lease_fence must be positive")
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if (
            job is None
            or job.lease_fence != lease_fence
            or job.state not in {"processing", "generating", "delivering"}
            or job.lease_expires_at is None
            or job.lease_expires_at <= current
        ):
            raise JobLeaseLost("job lease is no longer active")
        job.lease_expires_at = _lease_deadline(now=current, lease_seconds=lease_seconds)
        job.updated_at = current

    def reconcile_persisted_answer(
        self, *, job_id: UUID, lease_fence: int | None = None, now: datetime | None = None
    ) -> bool:
        """Turn a persisted deterministic reply into delivery work without regeneration."""

        validate_uuid(job_id, "job_id")
        if lease_fence is not None and lease_fence <= 0:
            raise ValueError("lease_fence must be positive")
        current = _now(now)
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if job is None or job.kind != "answer" or job.reply_message_id is None or job.chat_id is None:
            return False
        if lease_fence is not None and job.lease_fence != lease_fence:
            raise JobLeaseLost("job lease is no longer active")
        answer = self._persisted_answer_for_job(job)
        if answer is None:
            return False
        # A completed/active delivery state is already authoritative.  Do not
        # clear its lease merely because a reconciler observes the same reply.
        if job.state in {"answered", "delivering", "delivered", "failed"}:
            return True
        active_matching_lease = (
            lease_fence is not None
            and job.lease_fence == lease_fence
            and job.lease_expires_at is not None
            and job.lease_expires_at > current
        )
        no_active_owner = job.lease_expires_at is None or job.lease_expires_at <= current
        if job.state not in {"pending", "processing", "generating", "uncertain"} or not (
            active_matching_lease or no_active_owner
        ):
            raise JobLeaseLost("job lease is no longer active")
        job.answer_message_id = answer.id
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = current
        return True

    def quarantine_expired_generations(
        self, *, limit: int = 50, now: datetime | None = None
    ) -> int:
        """Make crashed in-flight generations visible without re-running them."""

        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        current = _now(now)
        jobs = list(
            self._session.scalars(
                select(RagChatJob)
                .where(
                    RagChatJob.state == "generating",
                    RagChatJob.lease_expires_at.is_not(None),
                    RagChatJob.lease_expires_at <= current,
                )
                .order_by(RagChatJob.lease_expires_at.asc(), RagChatJob.id.asc())
                .with_for_update(skip_locked=True)
                .limit(limit)
            )
        )
        for job in jobs:
            answer = self._persisted_answer_for_job(job)
            if answer is not None:
                job.answer_message_id = answer.id
                job.state = "answered"
                job.failure_kind = None
            else:
                job.state = "uncertain"
                job.failure_kind = "generation_lease_expired"
            job.lease_expires_at = None
            job.updated_at = current
        return len(jobs)

    def persist_answer_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        chat_id: UUID,
        reply_message_id: UUID,
        source_message_id: UUID | None = None,
        content: str,
        token_count: int | None = None,
        response_time_ms: int | None = None,
        model_used: str = "",
    ) -> Message:
        """Persist a deterministic answer and advance its job in one transaction.

        The active ``generating`` lease is checked before the message write, so
        a worker that lost its fence cannot publish an obsolete answer.
        """

        validate_access_user_id(access.user_id)
        validate_uuid(chat_id, "chat_id")
        validate_uuid(reply_message_id, "reply_message_id")
        if source_message_id is not None:
            validate_uuid(source_message_id, "source_message_id")
        current = utc_now()
        self._locked_owned_chat(access=access, chat_id=chat_id)
        job = self._active_lease(
            job_id=job_id, lease_fence=lease_fence, state="generating", now=current
        )
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id != chat_id
            or job.reply_message_id != reply_message_id
        ):
            raise JobLeaseLost("job source binding is no longer active")
        # Local imports avoid a cyclic dependency at module import time.
        from .chat import ChatRepository
        from .messages import MessageRepository

        # The source question was durably persisted under this job's processing
        # fence. The locked owner row prevents a deleted chat from reappearing.
        answer = MessageRepository(self._session).persist_message(
            access=access,
            chat_id=chat_id,
            message_id=reply_message_id,
            role="assistant",
            content=content,
            token_count=token_count,
            response_time_ms=response_time_ms,
            model_used=model_used,
        )
        if source_message_id is not None:
            source = self._session.scalar(
                select(Message).where(
                    Message.id == source_message_id,
                    Message.chat_id == chat_id,
                    Message.role == "user",
                )
            )
            if source is None:
                raise JobLeaseLost("answer source binding is no longer active")
            source.error_flag = False
        job.answer_message_id = answer.id
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = current
        return answer

    def mark_source_error_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        chat_id: UUID,
        source_message_id: UUID,
    ) -> bool:
        """Mark only an active job's owned source after a confirmed failure."""

        validate_uuid(chat_id, "chat_id")
        validate_uuid(source_message_id, "source_message_id")
        self._locked_owned_chat(access=access, chat_id=chat_id)
        job = self._active_lease(
            job_id=job_id, lease_fence=lease_fence, state="generating", now=utc_now()
        )
        if job.kind != "answer" or job.owner_user_id != access.user_id or job.chat_id != chat_id:
            raise JobLeaseLost("answer job source binding is no longer active")
        result = self._session.execute(
            update(Message)
            .where(
                Message.id == source_message_id,
                Message.chat_id == chat_id,
                Message.role == "user",
            )
            .values(error_flag=True)
        )
        if not result.rowcount:
            raise JobLeaseLost("answer source binding is no longer active")
        return True

    def prepare_source_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        chat_id: UUID,
        source_persistence_id: UUID,
        recent_limit: int,
    ) -> PreparedRagAnswerSource:
        """Write the current source under its active processing fence.

        Acceptance deliberately creates no source message: an earlier answer
        can be generated after a later handoff has arrived.  Preparing in the
        claimed per-channel order makes the memory boundary include that prior
        answer while excluding later questions, and the owned chat lock means
        a deleted chat is never recreated by a stale worker.
        """

        validate_uuid(chat_id, "chat_id")
        validate_uuid(source_persistence_id, "source_persistence_id")
        if not 1 <= recent_limit <= 100:
            raise ValueError("recent_limit must be between 1 and 100")
        self._locked_owned_chat(access=access, chat_id=chat_id)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=utc_now())
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id != chat_id
            or job.question is None
            or job.reply_message_id is None
        ):
            raise JobLeaseLost("answer job source binding is no longer active")
        from .memory import ChatMemoryRepository
        from .messages import MessageRepository

        MessageRepository(self._session).persist_message(
            access=access,
            chat_id=chat_id,
            message_id=source_persistence_id,
            role="user",
            content=job.question,
        )
        existing = self._session.get(Message, job.reply_message_id)
        if existing is not None:
            if existing.chat_id != chat_id or existing.role != "assistant":
                raise JobConflict("reply identifier is bound to different data")
            return PreparedRagAnswerSource(existing_reply=existing.content, memory=None)
        memory = ChatMemoryRepository(self._session).get_context(
            access=access,
            chat_id=chat_id,
            recent_limit=recent_limit,
            through_message_id=source_persistence_id,
        )
        return PreparedRagAnswerSource(existing_reply=None, memory=memory)

    def persist_answer_and_enqueue_followups_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        chat_id: UUID,
        reply_message_id: UUID,
        source_message_id: UUID | None = None,
        content: str,
        token_count: int | None = None,
        response_time_ms: int | None = None,
        model_used: str = "",
        summary_job_id: UUID,
        title_job_id: UUID | None = None,
        title_question: str | None = None,
    ) -> Message:
        """Atomically publish an answer and its bounded metadata intent.

        The worker supplies only deterministic auxiliary IDs.  A failed title
        or summary enqueue therefore rolls back the reply state as well, so a
        recovery never delivers an answer whose required follow-up intent was
        silently lost.
        """

        answer = self.persist_answer_if_fenced(
            job_id=job_id,
            lease_fence=lease_fence,
            access=access,
            chat_id=chat_id,
            reply_message_id=reply_message_id,
            source_message_id=source_message_id,
            content=content,
            token_count=token_count,
            response_time_ms=response_time_ms,
            model_used=model_used,
        )
        job = self._session.get(RagChatJob, job_id)
        if job is None or job.kind != "answer":
            raise JobLeaseLost("answer job disappeared during fenced persistence")
        self.accept_or_coalesce_summary(
            access=access,
            job_id=summary_job_id,
            site=job.site,
            channel_id=job.channel_id,
            question_message_id=job.question_message_id,
            question=job.question or "",
            chat_id=chat_id,
        )
        if title_job_id is not None:
            if title_question is None:
                raise ValueError("title_question is required with title_job_id")
            from .chat import ChatRepository

            if ChatRepository(self._session).has_default_title(access=access, chat_id=chat_id):
                self.accept_generation_job(
                    access=access,
                    job_id=title_job_id,
                    kind="title",
                    site=job.site,
                    channel_id=job.channel_id,
                    question_message_id=f"title:{chat_id}",
                    question=title_question,
                    chat_id=chat_id,
                )
        return answer

    def _accept(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        kind: str,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str | None,
        chat_id: UUID | None,
        reply_message_id: UUID | None,
        queue_limits: tuple[int, int] | None,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        validate_access_user_id(access.user_id)
        validate_uuid(job_id, "job_id")
        if chat_id is not None:
            validate_uuid(chat_id, "chat_id")
        if reply_message_id is not None:
            validate_uuid(reply_message_id, "reply_message_id")
        if kind not in VALID_RAG_CHAT_JOB_KINDS:
            raise ValueError("job kind is invalid")
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        request_id, trace_id, traceparent = _durable_correlation(
            request_id=request_id, trace_id=trace_id, traceparent=traceparent
        )
        if question is not None:
            validate_text_content(question)
            if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
                raise ValueError("question exceeds the MariaDB TEXT byte limit")
        if kind == "answer" and (question is None or reply_message_id is None):
            raise ValueError("answer jobs require question and reply_message_id")
        key = self.job_key_for(
            kind=kind, site=site, channel_id=channel_id, question_message_id=question_message_id,
            source_revision=source_revision,
        )
        question_digest = hashlib.sha256(question.encode("utf-8")).hexdigest() if question is not None else None
        fields = {
            "owner_user_id": access.user_id,
            "kind": kind,
            "site": site,
            "channel_id": channel_id,
            "question_message_id": question_message_id,
            "source_revision": source_revision,
            "question": question,
            "question_digest": question_digest,
            "chat_id": chat_id,
            "reply_message_id": reply_message_id,
            "job_key": key,
            "request_id": request_id,
            "trace_id": trace_id,
            "traceparent": traceparent,
        }
        existing = self._find_matching_job(job_id=job_id, **fields)
        if existing is not None:
            return existing
        if queue_limits is not None:
            # The coordinator has already acquired locks on this exact DB
            # connection before beginning this fresh transaction.
            existing = self._find_matching_job(job_id=job_id, **fields)
            if existing is not None:
                return existing
            self._assert_acceptance_capacity(
                owner_user_id=access.user_id,
                global_limit=queue_limits[0],
                owner_limit=queue_limits[1],
            )
            return self._insert_or_recover_job(job_id=job_id, **fields)
        return self._insert_or_recover_job(job_id=job_id, **fields)

    def _find_matching_job(self, *, job_id: UUID, **fields) -> RagChatJob | None:
        by_id = self._session.get(RagChatJob, job_id)
        by_key = self._session.scalar(
            select(RagChatJob).where(RagChatJob.job_key == fields["job_key"]).with_for_update()
        )
        if by_id is None and by_key is None:
            return None
        if by_id is None or by_key is None or by_id.id != by_key.id:
            raise JobConflict("job identity conflicts with another durable source binding")
        self._assert_same_job(by_id, **fields)
        return by_id

    @staticmethod
    def _answer_fields(
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str,
        chat_id: UUID,
        reply_message_id: UUID,
    ) -> dict[str, object]:
        validate_access_user_id(access.user_id)
        validate_uuid(chat_id, "chat_id")
        validate_uuid(reply_message_id, "reply_message_id")
        validate_text_content(question)
        if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("question exceeds the MariaDB TEXT byte limit")
        normalized_site = validate_job_site(site)
        normalized_channel = validate_job_source_identifier(channel_id, "channel_id")
        normalized_question_id = validate_job_source_identifier(question_message_id, "question_message_id")
        revision = _source_revision(source_revision)
        return {
            "owner_user_id": access.user_id,
            "kind": "answer",
            "site": normalized_site,
            "channel_id": normalized_channel,
            "question_message_id": normalized_question_id,
            "source_revision": revision,
            "question": question,
            "question_digest": hashlib.sha256(question.encode("utf-8")).hexdigest(),
            "chat_id": chat_id,
            "reply_message_id": reply_message_id,
            "job_key": RagChatJobRepository.job_key_for(
                kind="answer",
                site=normalized_site,
                channel_id=normalized_channel,
                question_message_id=normalized_question_id,
                source_revision=revision,
            ),
        }

    def _create_chat_for_new_job(
        self,
        *,
        access: StudentAccessContext,
        chat_id: UUID,
    ) -> None:
        """Create only the owned derived chat with a newly accepted job."""

        from .chat import ChatRepository

        ChatRepository(self._session).get_or_create_chat(access=access, chat_id=chat_id)

    def _insert_or_recover_job(self, *, job_id: UUID, **fields) -> RagChatJob:
        job = RagChatJob(id=job_id, **fields)
        try:
            with self._session.begin_nested():
                self._session.add(job)
                self._session.flush()
            return job
        except IntegrityError:
            winner = self._session.scalar(
                select(RagChatJob)
                .where(or_(RagChatJob.id == job_id, RagChatJob.job_key == fields["job_key"]))
                .with_for_update()
            )
            if winner is None:
                raise
            self._assert_same_job(winner, **fields)
            return winner

    def _assert_acceptance_capacity(
        self, *, owner_user_id: str, global_limit: int, owner_limit: int
    ) -> None:
        if isinstance(global_limit, bool) or not isinstance(global_limit, int) or global_limit < 1:
            raise ValueError("global_queue_limit must be a positive integer")
        if isinstance(owner_limit, bool) or not isinstance(owner_limit, int) or owner_limit < 1:
            raise ValueError("owner_queue_limit must be a positive integer")
        nonterminal = RagChatJob.state.not_in({"delivered", "failed"})
        global_count = self._session.scalar(select(func.count()).select_from(RagChatJob).where(nonterminal))
        if int(global_count or 0) >= global_limit:
            raise JobQueueFull("rag chat queue is full")
        owner_count = self._session.scalar(
            select(func.count())
            .select_from(RagChatJob)
            .where(nonterminal, RagChatJob.owner_user_id == owner_user_id)
        )
        if int(owner_count or 0) >= owner_limit:
            raise JobQueueFull("student rag chat queue is full")


    @staticmethod
    def _assert_same_job(
        job: RagChatJob,
        *,
        owner_user_id: str,
        kind: str,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int,
        question: str | None,
        question_digest: str | None,
        chat_id: UUID | None,
        reply_message_id: UUID | None,
        job_key: str,
        raven_reply_message_id: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> None:
        # Correlation is first-acceptance metadata, deliberately outside the
        # deterministic source identity.  A retry can arrive under a fresh
        # HTTP request/span yet must return the already accepted job without
        # replacing its durable root lineage.
        del request_id, trace_id, traceparent
        if (
            job.job_key != job_key
            or job.owner_user_id != owner_user_id
            or job.kind != kind
            or job.site != site
            or job.channel_id != channel_id
            or job.question_message_id != question_message_id
            # SQLAlchemy's Python-side default is assigned on flush; accept
            # an unflushed legacy fixture/row as revision zero.  Persisted
            # schema rows are non-null after the additive migration.
            or (job.source_revision if job.source_revision is not None else 0) != source_revision
            or job.question != question
            or job.question_digest != question_digest
            or job.chat_id != chat_id
            or job.reply_message_id != reply_message_id
            # Native acceptance happens before a Raven receipt exists.  A
            # duplicate source event after successful delivery therefore must
            # replay the immutable source job even though the durable row now
            # has an additional, callback-confirmed reply name.  When a
            # caller does supply a name, it remains an exact binding check.
            or (
                raven_reply_message_id is not None
                and job.raven_reply_message_id != raven_reply_message_id
            )
        ):
            raise JobConflict("job identity is already bound to different data")

    def _active_lease(
        self, *, job_id: UUID, lease_fence: int, state: str, now: datetime | None
    ) -> RagChatJob:
        validate_uuid(job_id, "job_id")
        if lease_fence <= 0:
            raise ValueError("lease_fence must be positive")
        current = _now(now)
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if (
            job is None
            or job.state != state
            or job.lease_fence != lease_fence
            or job.lease_expires_at is None
            or job.lease_expires_at <= current
        ):
            raise JobLeaseLost("job lease is no longer active")
        return job

    def _locked_owned_chat(self, *, access: StudentAccessContext, chat_id: UUID) -> Chat:
        validate_access_user_id(access.user_id)
        validate_uuid(chat_id, "chat_id")
        chat = self._session.scalar(
            select(Chat).where(Chat.id == chat_id, Chat.user_id == access.user_id).with_for_update()
        )
        if chat is None:
            raise ChatNotFound("chat is not accessible to this user")
        return chat

    @staticmethod
    def _complete_auxiliary(job: RagChatJob, current: datetime) -> None:
        if job.kind not in {"title", "summary"}:
            raise ValueError("only title and summary jobs finish without delivery")
        job.state = "delivered"
        job.lease_expires_at = None
        job.completed_at = current
        job.updated_at = current

    def _persisted_answer_for_job(self, job: RagChatJob) -> Message | None:
        if job.kind != "answer" or job.reply_message_id is None or job.chat_id is None:
            return None
        answer = self._session.get(Message, job.reply_message_id)
        chat = self._session.get(Chat, job.chat_id)
        if (
            answer is None
            or chat is None
            or answer.chat_id != job.chat_id
            or answer.role != "assistant"
            or chat.user_id != job.owner_user_id
        ):
            return None
        return answer

    @staticmethod
    def _claimed(job: RagChatJob) -> ClaimedRagChatJob:
        if job.lease_expires_at is None:
            raise RuntimeError("claimed job has no lease deadline")
        return ClaimedRagChatJob(
            id=job.id,
            kind=job.kind,
            owner_user_id=job.owner_user_id,
            site=job.site,
            channel_id=job.channel_id,
            question_message_id=job.question_message_id,
            source_revision=job.source_revision,
            question=job.question,
            question_digest=job.question_digest,
            request_id=job.request_id,
            trace_id=job.trace_id,
            traceparent=job.traceparent,
            chat_id=job.chat_id,
            reply_message_id=job.reply_message_id,
            state=job.state,
            attempts=job.attempts,
            pre_dispatch_retry_count=job.pre_dispatch_retry_count,
            first_pre_dispatch_at=job.first_pre_dispatch_at,
            lease_fence=job.lease_fence,
            lease_expires_at=job.lease_expires_at,
            # MariaDB DATETIME has no zone bit.  Its server/default contract is
            # UTC, so make that contract explicit in the detached worker DTO.
            # Do not change storage or infer a host-local timezone here.
            accepted_at=normalize_utc(job.accepted_at),
            summary_coalesce_version=int(job.summary_coalesce_version or 0),
        )


class RagChatJobAcceptanceCoordinator:
    """Own a fresh transaction whose advisory locks survive through commit.

    The coordinator is deliberately the only capacity-enforcing entry point.
    It acquires MariaDB named locks before the transaction begins, commits the
    acceptance transaction, releases the locks, then returns its connection to
    the pool.  It never performs network I/O while those locks are held.
    """

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory
        bind = getattr(session_factory, "kw", {}).get("bind")
        if not isinstance(bind, Engine):
            raise ValueError("job acceptance requires an Engine-bound session factory")
        self._engine = bind

    def accept_answer(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        question: str,
        chat_id: UUID,
        reply_message_id: UUID,
        global_queue_limit: int,
        owner_queue_limit: int,
    ) -> RagChatJob:
        names = self._lock_names(access.user_id)
        connection = self._engine.connect()
        acquired: list[str] = []
        try:
            for name in names:
                locked = connection.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": name}).scalar_one()
                if locked != 1:
                    raise JobQueueFull("rag chat queue is busy")
                acquired.append(name)
            # GET_LOCK is a SELECT and can start a transaction.  End it
            # before the acceptance transaction establishes its snapshot.
            connection.commit()
            with self._session_factory(bind=connection) as session:
                with session.begin():
                    return RagChatJobRepository(session).accept_answer_in_transaction(
                        access=access,
                        job_id=job_id,
                        site=site,
                        channel_id=channel_id,
                        question_message_id=question_message_id,
                        question=question,
                        chat_id=chat_id,
                        reply_message_id=reply_message_id,
                        global_queue_limit=global_queue_limit,
                        owner_queue_limit=owner_queue_limit,
                    )
        finally:
            # The session context commits or rolls back before this point.
            # Release while the same connection is still checked out.
            cleanup_failed = False
            for name in reversed(acquired):
                try:
                    released = connection.execute(
                        text("SELECT RELEASE_LOCK(:name)"), {"name": name}
                    ).scalar_one()
                    cleanup_failed = cleanup_failed or released != 1
                except Exception:
                    cleanup_failed = True
            try:
                connection.rollback()
            except Exception:
                cleanup_failed = True
            finally:
                if cleanup_failed:
                    # A possibly lock-owning physical connection must
                    # never return to the pool for another tenant/request.
                    connection.invalidate()
                try:
                    connection.close()
                except Exception:
                    cleanup_failed = True
            if cleanup_failed and sys.exc_info()[0] is None:
                raise RuntimeError("rag chat advisory lock release failed") from None

    def accept_native_answer(
        self,
        *,
        access: StudentAccessContext,
        job_id: UUID,
        site: str,
        channel_id: str,
        question_message_id: str,
        source_revision: int = 0,
        question: str,
        question_digest: str,
        raven_reply_message_id: str | None,
        global_queue_limit: int,
        owner_queue_limit: int,
        request_id: str | None = None,
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> RagChatJob:
        """Run native acceptance under the same strict advisory quota locks."""

        names = self._lock_names(access.user_id)
        connection = self._engine.connect()
        acquired: list[str] = []
        try:
            for name in names:
                if connection.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": name}).scalar_one() != 1:
                    raise JobQueueFull("rag chat queue is busy")
                acquired.append(name)
            connection.commit()
            with self._session_factory(bind=connection) as session:
                with session.begin():
                    return RagChatJobRepository(session).accept_native_answer_in_transaction(
                        access=access, job_id=job_id, site=site, channel_id=channel_id,
                        question_message_id=question_message_id, source_revision=source_revision, question=question,
                        question_digest=question_digest, raven_reply_message_id=raven_reply_message_id,
                        global_queue_limit=global_queue_limit, owner_queue_limit=owner_queue_limit,
                        request_id=request_id, trace_id=trace_id, traceparent=traceparent,
                    )
        finally:
            failed = False
            for name in reversed(acquired):
                try:
                    failed = connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name}).scalar_one() != 1 or failed
                except Exception:
                    failed = True
            try:
                connection.rollback()
            except Exception:
                failed = True
            if failed:
                connection.invalidate()
            connection.close()
    def _lock_names(self, owner_user_id: str) -> tuple[str, str]:
        # MySQL advisory locks are server-wide. Hash the schema/user so raw
        # tenant identity never enters a lock name or a diagnostic.
        schema = self._engine.url.database or "default"
        schema_hash = hashlib.sha256(schema.encode("utf-8")).hexdigest()[:16]
        owner_hash = hashlib.sha256(owner_user_id.encode("utf-8")).hexdigest()[:32]
        return f"rj:{schema_hash}:global", f"rj:{schema_hash}:owner:{owner_hash}"


@dataclass(frozen=True)
class NativeAcceptedJob:
    id: UUID
    state: str
    raven_reply_message_id: str | None


class RagChatJobNativeStore:
    """Native-only job facade; it never creates or queries Chat/Message rows."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory
        self._acceptance = RagChatJobAcceptanceCoordinator(session_factory)

    def accept_native_answer(self, **kwargs) -> NativeAcceptedJob:
        job = self._acceptance.accept_native_answer(**kwargs)
        return NativeAcceptedJob(job.id, job.state, job.raven_reply_message_id)

    def persist_native_answer_if_fenced(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_native_answer_if_fenced(**kwargs)

    def load_native_answer_for_delivery(self, **kwargs) -> str | None:
        with self._session_factory() as session:
            return RagChatJobRepository(session).load_native_answer_for_delivery(**kwargs)

    def reconcile_native_persisted_answer(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).reconcile_native_persisted_answer(**kwargs)

    def record_native_delivery_receipt(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).record_native_delivery_receipt(**kwargs)

    def record_native_delivery_receipt_and_enqueue_followups(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).record_native_delivery_receipt_and_enqueue_followups(**kwargs)

    def load_native_answer_context(self, **kwargs) -> NativeAnswerContext | None:
        with self._session_factory() as session:
            return RagChatJobRepository(session).load_native_answer_context(**kwargs)

    def superseded_native_reply_message_ids(self, **kwargs) -> frozenset[str]:
        with self._session_factory() as session:
            return RagChatJobRepository(session).superseded_native_reply_message_ids(**kwargs)

    def accept_native_generation_job(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_native_generation_job(**kwargs)

    def accept_or_coalesce_native_summary(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_or_coalesce_native_summary(**kwargs)

    def complete_native_title_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).complete_native_title_if_fenced(**kwargs)

    def complete_native_summary_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).complete_native_summary_if_fenced(**kwargs)

    def invalidate_native_summary_if_fenced(self, **kwargs) -> bool:
        from .memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).invalidate_native_summary_if_fenced(**kwargs)


class RagChatJobWorkerStore:
    """Short transaction facade for dispatcher operations after model I/O."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def persist_answer_if_fenced(self, **kwargs) -> Message:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_answer_if_fenced(**kwargs)

    def mark_source_error_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).mark_source_error_if_fenced(**kwargs)

    def prepare_source_if_fenced(self, **kwargs) -> PreparedRagAnswerSource:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).prepare_source_if_fenced(**kwargs)

    def persist_answer_and_enqueue_followups_if_fenced(self, **kwargs) -> Message:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_answer_and_enqueue_followups_if_fenced(**kwargs)

    def reconcile_persisted_answer(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).reconcile_persisted_answer(**kwargs)

    def get_owned_answer_job(self, **kwargs) -> OwnedAnswerJobStatus | None:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).get_owned_answer_job(**kwargs)

    def cancel_uncertain_answer(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).cancel_uncertain_answer(**kwargs)

    def accept_generation_job(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_generation_job(**kwargs)

    def accept_or_coalesce_summary(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_or_coalesce_summary(**kwargs)

    def complete_summary_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).complete_summary_if_fenced(**kwargs)

    def complete_title_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).complete_title_if_fenced(**kwargs)

    def set_generated_title_if_default(self, **kwargs) -> bool:
        from .chat import ChatRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatRepository(session).set_generated_title_if_default(**kwargs)

    def has_default_title(self, **kwargs) -> bool:
        from .chat import ChatRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatRepository(session).has_default_title(**kwargs)

    def load_summary_work(self, **kwargs):
        from .memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).summary_work(**kwargs)

    def compare_and_set_summary(self, **kwargs) -> bool:
        from .memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).compare_and_set_summary(**kwargs)

    def list_active_facts(self, **kwargs):
        from .memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).list_active_facts(**kwargs)

    def invalidate_native_summary_if_fenced(self, **kwargs) -> bool:
        from .memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).invalidate_native_summary_if_fenced(**kwargs)
