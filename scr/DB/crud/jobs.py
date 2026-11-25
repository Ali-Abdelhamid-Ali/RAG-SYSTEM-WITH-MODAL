"""Fenced, short-transaction durable work ledger for Raven chat jobs."""

from __future__ import annotations

from dataclasses import dataclass, replace as _dataclass_replace
from datetime import datetime, timedelta
from enum import Enum
import hashlib
import json
import random
import re
import time
from contextlib import suppress
from typing import Literal
from uuid import UUID

from sqlalchemy import Engine, and_, exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from scr.stores.access import StudentAccessContext

from ..models.base import normalize_utc, utc_now
from scr.DB.transient_errors import transient_db_errno
from ..models.rag_chat_job import RagChatJob
from ..models.user_memory_fact import UserMemoryFact
from scr.DB.schemas.course_selection import CourseSelectionState
from scr.stores.library.answer_contract import is_canonical_cited_literal_refusal
from ..schemas.native_library import (
    NativeAnswerDecision, NativeLibrarySelection, is_widened_selection, outside_sources_declared,
    outside_sources_declaration_required,
    require_single_course,
)
from scr.DB.schemas.pending_files import FILE_STAGING_FAILURE_KIND, encode_pending_file_keys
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
from .memory import ChatMemoryRepository
from .ownership import ChatNotFound
from .raven_provenance import canonical_raven_provenance_key
from scr.integrations.raven_native_source import deterministic_native_conversation_state_id
from scr.shared.mobile_channel import MOBILE_CHANNEL_PREFIX


#: How long after a terminal answer failure the dispatcher keeps trying to
#: deliver the short failure notice to Raven (first-question fixes,
#: 2026-10-11).  It bounds retries against an unavailable bridge, and it keeps
#: a newly deployed dispatcher from posting notices into threads whose
#: failures happened long ago.
FAILURE_NOTICE_WINDOW_SECONDS = 3_600
#: Terminal failures that never get a notice.  The source was edited, deleted
#: or is no longer the student's (a newer revision owns the thread, or the
#: bridge would refuse the callback anyway), or the student cancelled an
#: uncertain answer themselves.
FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS = frozenset(
    {"stale_source", "delivery_source_gone", "native_source_stale", "cancelled"}
)
#: The ``failure_kind`` values a model wait writes when it requeues an answer
#: (the durable answer queue, 2026-11-01): the model upstream was starting
#: (``model_cold_start``) or refused the work before dispatch because it was
#: at capacity (``model_capacity``).  Declared once here, where the row lives;
#: the dispatcher imports it and the trace exporter mirrors it by value.
MODEL_COLD_START_FAILURE_KIND = "model_cold_start"
MODEL_CAPACITY_FAILURE_KIND = "model_capacity"
ModelWaitFailureKind = Literal["model_cold_start", "model_capacity"]
MODEL_WAIT_FAILURE_KINDS: frozenset[str] = frozenset({MODEL_COLD_START_FAILURE_KIND, MODEL_CAPACITY_FAILURE_KIND})
#: B9 (release 2026-11-08): ``file_staging`` -- the answer waits for a file
#: sent with its question to finish indexing (``pending_file_keys_json``).  A
#: queue wait like the model's (same deadline, kept across claims) but
#: deliberately *not* a model wait: it never asks for the GPU's readiness.
#: Every ``failure_kind`` a queue wait writes; each survives a claim.
QUEUE_WAIT_FAILURE_KINDS: frozenset[str] = MODEL_WAIT_FAILURE_KINDS | {FILE_STAGING_FAILURE_KIND}
#: The least time an answer must have been ``uncertain`` before an operator may
#: fail it (M13 F4, ``python -m tools.chat_jobs``).  No worker claims an
#: uncertain job, so none moves it on its own (only the owner's
#: ``cancel_uncertain_answer`` does); the floor keeps the operator well clear
#: of a transition into ``uncertain`` that has only just happened.
OPERATOR_UNCERTAIN_MIN_AGE_SECONDS = 600


@dataclass(frozen=True)
class OpenNativeAnswer:
    """One native answer job, as the Raven inbox reconciler reads it (WS2).

    Identifiers only -- never the question or any answer text.  ``state`` is
    one of ``OPEN_NATIVE_ANSWER_STATES``, or ``failed`` for a silent failure.
    """

    job_id: UUID
    owner_user_id: str
    site: str
    channel_id: str
    question_message_id: str
    source_revision: int
    state: str
    #: B3 (2026-11-05): ``model_cold_start`` while the answer waits for a
    #: sleeping model (``MODEL_WAIT_FAILURE_KINDS``); never an answer text.
    failure_kind: str | None = None


#: Job states that hold no acceptance capacity (``_assert_acceptance_capacity``):
#: finished, or quarantined as ``uncertain`` -- never claimed again (2026-11-10).
QUEUE_CAPACITY_FREE_STATES = frozenset({"delivered", "failed", "uncertain"})
#: A native acceptance that lost a deadlock or snapshot conflict runs again
#: (``scr.DB.transient_errors``), with a jittered backoff from this base.
_SUMMARY_SELECTION_UNSET = object()
ACCEPT_CONFLICT_RETRIES = 5
ACCEPT_CONFLICT_BACKOFF_SECONDS = 0.02
#: Answer states the reconciler treats as open: accepted, not yet delivered
#: or terminally failed.
OPEN_NATIVE_ANSWER_STATES = frozenset({"pending", "processing", "generating", "answered", "delivering", "uncertain"})
#: The states of an answer that may be waiting for a cold model (B3): requeued
#: (``pending``) or claimed again and probing (``processing``), never later.
_WAITING_FOR_MODEL_STATES = frozenset({"pending", "processing"})
#: The states a deleted question can still cancel without racing a lease:
#: ``pending`` (unclaimed) and ``uncertain`` (waiting for an operator).
_CANCELLABLE_FOR_DELETED_SOURCE = frozenset({"pending", "uncertain"})


def _open_native_answer(row: RagChatJob) -> OpenNativeAnswer:
    return OpenNativeAnswer(
        job_id=row.id, owner_user_id=row.owner_user_id, site=row.site, channel_id=row.channel_id,
        question_message_id=row.question_message_id, source_revision=row.source_revision, state=row.state,
        failure_kind=row.failure_kind,
    )


@dataclass(frozen=True)
class UncertainAnswerJob:
    """One ``uncertain`` native answer, as the operator tool lists it.

    It carries identifiers and times only -- never the question, the owner
    or any answer text.  ``site`` and ``channel_id`` are for the caller to
    pseudonymise; ``waiting_jobs`` counts the later answers of the same
    thread that the claim barrier holds back behind this one.
    """

    job_id: UUID
    site: str
    channel_id: str
    failure_kind: str | None
    accepted_at: datetime
    uncertain_since: datetime
    waiting_jobs: int


@dataclass(frozen=True)
class UncertainResolution:
    """What ``resolve_uncertain_answer_by_operator`` did.

    ``outcome`` is one of ``resolved`` (the job is ``failed``),
    ``answer_recovered`` (an intact durable answer was found, and the job is
    ``answered`` for the dispatcher to deliver), ``not_found``,
    ``not_uncertain`` or ``too_recent``; only the first two wrote anything.
    ``notice_due`` says whether the dispatcher's failure-notice claim can
    pick a ``resolved`` job up (a ``failure_kind`` outside the excluded set,
    a question digest, and no reply bound yet).
    """

    outcome: str
    job_id: UUID
    failure_kind: str | None = None
    uncertain_since: datetime | None = None
    notice_due: bool = False


#: ``rag_chat_jobs.answer_reason`` of a reply the dispatcher writes itself for
#: a course command or a withdrawn-course notice (M13 T15).  The column is
#: ``String(64)`` with no CHECK.  ``scr/integrations/assistant_commands.py``
#: ``ASSISTANT_COMMAND_ANSWER_REASON`` is the same value.
ASSISTANT_TURN_ANSWER_REASON = "assistant_command"
#: The same marker, written at *acceptance* when the question carried an image
#: but the conversation had chosen no course: the dispatcher answers it with a
#: fixed "choose a course first" line.  It becomes ``assistant_command`` when
#: that reply is stored.
ASSISTANT_TURN_IMAGE_REASON = "assistant_command_image"
#: Every ``answer_reason`` that marks an assistant turn.  Written at acceptance
#: (before any reply exists), so the dispatcher never re-derives the decision:
#: a marked job is always answered with a fixed reply, never by the model.
ASSISTANT_TURN_REASONS = frozenset({ASSISTANT_TURN_ANSWER_REASON, ASSISTANT_TURN_IMAGE_REASON})


class JobConflict(ValueError):
    """A deterministic job identity was replayed with changed immutable data."""


class JobLeaseLost(RuntimeError):
    """A worker tried to update a job after its fencing lease was lost."""


class JobQueueFull(RuntimeError):
    """Durable acceptance was rejected before a job row was created."""


class StudentQuestionQuotaExceeded(RuntimeError):
    """The student's accepted questions reached the supplied window limit."""


@dataclass(frozen=True)
class StudentQuestionQuota:
    """Caller-owned quota policy applied atomically during acceptance."""
    since: datetime
    limit: int

    def __post_init__(self) -> None:
        if not isinstance(self.since, datetime) or self.since.tzinfo is None or self.since.utcoffset() is None:
            raise ValueError("question quota since must be timezone-aware")
        if isinstance(self.limit, bool) or not isinstance(self.limit, int) or self.limit < 1:
            raise ValueError("question quota limit must be a positive integer")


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
    rag_library_selection_json: str | None
    rag_library_selection_digest: str | None
    rag_library_selection_version: int | None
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
    # Present for every claim; the failure-notice path reads it to choose the
    # closed notice wording.  Never shown to a student as such.
    failure_kind: str | None = None
    # M13 T15: an assistant-turn marker (``ASSISTANT_TURN_REASONS``) written at
    # acceptance, or a stored answer's reason.  The dispatcher reads it to
    # answer a marked job with its fixed reply and to skip the cold-model wait.
    answer_reason: str | None = None
    # B9: the staging keys of the files this answer still waits for
    # (``scr.DB.schemas.pending_files``); ``None`` once none is pending.
    pending_file_keys_json: str | None = None


@dataclass(frozen=True)
class OwnedAnswerJobStatus:
    """Safe status projection for the S2S Raven bridge; no prompt or reply."""

    id: UUID
    state: str
    failure_kind: str | None
    updated_at: datetime
    answer_decision: NativeAnswerDecision | None


@dataclass(frozen=True)
class NativeReplyAnswerDecisionStatus:
    """Safe terminal decision state for one exact owned Raven reply."""

    state: str
    answer_decision: NativeAnswerDecision | None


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


def _native_answer_decision_from_job(job: RagChatJob) -> NativeAnswerDecision | None:
    """Parse a fenced server-written terminal snapshot, never raw browser data."""

    if job.answer_decision_json is None:
        return None
    try:
        return NativeAnswerDecision.from_canonical_json(job.answer_decision_json)
    except ValueError as error:
        # This column is written only through fenced repository methods. Treat
        # corruption as a server contract failure, never a partial UI result.
        raise JobConflict("native answer decision is invalid") from error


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



def _require_native_only(native_only: object) -> None:
    """Claims are native-only; the legacy projection claim was retired.

    ``False`` (projection-only) and ``None`` (mixed) both used to reach rows
    with ``chat_id`` set, whose ``chats``/``messages`` parents are dropped at
    the Alembic head.  They are refused rather than silently narrowed.
    """

    if native_only is not True:
        raise ValueError("the legacy projection claim was retired; only native_only=True is supported")

def _summary_proved_unneeded(answer_decision_json: str | None) -> bool:
    """``True`` only for a stored decision whose ``summary_due`` is exactly ``False``."""

    if not answer_decision_json:
        return False
    try:
        return json.loads(answer_decision_json).get("summary_due") is False
    except (TypeError, ValueError, AttributeError):
        return False


class RagChatJobRepository:
    """Durably accept and fence work without holding a DB session for I/O.

    A worker must first call :meth:`reconcile_native_persisted_answer` for an
    answer job, then lease it, and mark generation started immediately before
    its outbound request.  An expired generating job is quarantined as
    uncertain, never silently returned to pending work.

    The legacy-projection writers (``accept_answer_in_transaction``,
    ``prepare_source_if_fenced``, ``persist_answer_if_fenced`` and their
    title/summary/delivery siblings) were removed with the non-native
    persistence mode, and the last projection reader
    (``_persisted_answer_for_job``) with the legacy RAG path on 2026-10-06.
    Claims are native-only (``chat_id IS NULL``); ``native_only`` survives only
    so existing callers that pass ``True`` keep working.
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
        library_selection: NativeLibrarySelection | None = None,
        assistant_turn: bool = False,
        image_needs_course: bool = False,
        pending_file_keys: tuple[str, ...] = (),
    ) -> RagChatJob:
        """Accept a verified native source without creating Chat or Message rows.

        ``pending_file_keys`` (B9) names the files sent with the question; the
        answer waits for them (``pending_file_keys_json``).  It needs exactly
        one chosen course, else ``ValueError`` (the route's 422).

        ``assistant_turn`` (M13 T15) accepts a message the dispatcher answers
        itself, with no retrieval and no model: a course command
        (``/مواد``...), a question whose chosen courses could not be honoured,
        or (``image_needs_course``) an image sent before any course was
        chosen.  Such a job carries no selection and leaves the conversation's
        material binding untouched, so a bound conversation can still receive
        a command.  The decision is stored on the new job as its
        ``answer_reason`` marker (``ASSISTANT_TURN_REASONS``); the dispatcher
        reads it instead of guessing again, so a marked job is never answered
        by the model.
        """

        validate_access_user_id(access.user_id)
        validate_uuid(job_id, "job_id")
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
        source_revision = _source_revision(source_revision)
        request_id, trace_id, traceparent = _durable_correlation(
            request_id=request_id, trace_id=trace_id, traceparent=traceparent
        )
        if library_selection is not None and not isinstance(library_selection, NativeLibrarySelection):
            raise ValueError("library_selection must be a server-authorized NativeLibrarySelection")
        if not isinstance(assistant_turn, bool):
            raise ValueError("assistant_turn must be boolean")
        if assistant_turn and library_selection is not None:
            raise ValueError("an assistant turn carries no library selection")
        if not isinstance(image_needs_course, bool) or (image_needs_course and not assistant_turn):
            raise ValueError("image_needs_course requires an assistant turn")
        pending_json = encode_pending_file_keys(pending_file_keys)
        if pending_json is not None:
            if assistant_turn:
                raise ValueError("an assistant turn waits for no file")
            require_single_course(library_selection)
        if raven_reply_message_id is not None:
            raven_reply_message_id = validate_job_source_identifier(
                raven_reply_message_id, "raven_reply_message_id"
            )
        if question == "" and library_selection is not None and library_selection.images:
            # B1 (2026-11-10): an image sent with no text is a question as an
            # image; its source text is empty and its digest is of "".
            pass
        else:
            validate_text_content(question)
        if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("question exceeds the MariaDB TEXT byte limit")
        expected_digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
        if question_digest != expected_digest:
            raise JobConflict("native question digest does not match the exact source")
        # Idempotent replays and conflicting reuse of a job ID must never
        # advance the conversation's material epoch. Check durable identity
        # before taking the scope-binding write path.
        existing_by_id = self._session.get(RagChatJob, job_id)
        selection_json = library_selection.canonical_json if library_selection is not None else None
        selection_digest = library_selection.digest if library_selection is not None else None
        if existing_by_id is not None:
            if (
                existing_by_id.owner_user_id != access.user_id
                or existing_by_id.kind != "answer"
                or existing_by_id.site != site
                or existing_by_id.channel_id != channel_id
                or existing_by_id.question_message_id != question_message_id
                or existing_by_id.source_revision != source_revision
                or existing_by_id.question != question
                or existing_by_id.question_digest != question_digest
                or not _same_accepted_selection(
                    existing_by_id, library_selection, selection_json=selection_json,
                    selection_digest=selection_digest, pending_json=pending_json,
                    pending_file_keys=pending_file_keys,
                )
            ):
                raise JobConflict("job identity is already bound to different data")
            if raven_reply_message_id is not None and existing_by_id.raven_reply_message_id not in {None, raven_reply_message_id}:
                raise JobConflict("native reply identifier is already bound to different data")
            return existing_by_id
        binding = None if assistant_turn else ChatMemoryRepository(self._session).bind_native_library_selection(
            access=access,
            state_id=deterministic_native_conversation_state_id(site, channel_id),
            site=site,
            channel_id=channel_id,
            selection=library_selection,
        )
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
            "rag_library_selection_json": selection_json,
            "rag_library_selection_digest": selection_digest,
            "rag_library_selection_version": binding.selection_version if binding is not None else None,
            "pending_file_keys_json": pending_json,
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
        if assistant_turn and job.answer_content is None and job.answer_reason is None:
            # The acceptance decision, stored with the job it describes.
            job.answer_reason = ASSISTANT_TURN_IMAGE_REASON if image_needs_course else ASSISTANT_TURN_ANSWER_REASON
            self._session.flush()
        return job

    def persist_native_answer_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        content: str,
        answer_reason: str = "model",
        answer_decision: NativeAnswerDecision | None = None,
    ) -> RagChatJob:
        """Persist a native-only answer under its generating fence exactly once."""

        validate_access_user_id(access.user_id)
        if answer_reason not in {"model", "no_context"}:
            raise ValueError("native answer_reason is invalid")
        # ``outside_sources`` (M5.3) is a model-generated answer that displays no
        # citation; it is generated under this fence like any model answer.
        if answer_reason == "model" and (
            not isinstance(answer_decision, NativeAnswerDecision)
            or answer_decision.outcome not in {"model", "outside_sources"}
        ):
            raise ValueError("model native answer requires a canonical decision")
        if answer_reason == "no_context" and (not isinstance(answer_decision, NativeAnswerDecision) or answer_decision.outcome != "no_context"):
            raise ValueError("no-context native answer requires a canonical decision")
        validate_text_content(content)
        if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("answer exceeds the MariaDB TEXT byte limit")
        # M5.3 (decision ق-ت): the declaration is part of the stored text.  An
        # ``outside_sources`` answer that does not open with exactly one fixed
        # declaration and the separator is refused here too, so the worker's
        # rule is never the only guard.
        if (answer_decision.outcome == "outside_sources"
                and outside_sources_declaration_required(answer_decision.prompt_version)
                and not outside_sources_declared(content)
                and not is_canonical_cited_literal_refusal(
                    content, prompt_version=answer_decision.prompt_version,
                    outcome=answer_decision.outcome, source_count=answer_decision.source_count,
                    valid_citation_count=answer_decision.valid_citation_count,
                    cited_sentence_count=answer_decision.cited_sentence_count)):
            raise ValueError("outside-sources native answer must open with its declaration")
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=utc_now())
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id is not None
            or job.reply_message_id is not None
        ):
            raise JobLeaseLost("native answer job binding is no longer active")
        if job.answer_reason in ASSISTANT_TURN_REASONS:
            # M13 T15: acceptance decided this message gets a fixed reply.
            raise JobConflict("an assistant turn is never answered by the model")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if job.answer_content is not None and (
            job.answer_content != content
            or job.answer_content_digest != digest
            or job.answer_reason not in {None, answer_reason}
            or job.answer_decision_json not in {None, answer_decision.canonical_json}
        ):
            raise JobConflict("native answer is already bound to different content")
        job.answer_content = content
        job.answer_content_digest = digest
        job.answer_reason = answer_reason
        job.answer_decision_json = answer_decision.canonical_json
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = utc_now()
        return job

    def persist_native_no_context_answer_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        content: str,
        answer_decision: NativeAnswerDecision,
    ) -> RagChatJob:
        """Commit a deterministic no-context answer without provider-start state.

        A selected scope with no eligible source never contacts a model.  Its
        answer must therefore move directly from the claimed ``processing``
        lease to ``answered``; using ``generating`` would falsely imply an
        attempted provider call and make a transient write error ambiguous.
        """

        validate_access_user_id(access.user_id)
        if not isinstance(answer_decision, NativeAnswerDecision) or answer_decision.outcome not in {"no_context", "clarification"}:
            raise ValueError("no-context native answer requires a canonical decision")
        validate_text_content(content)
        if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("answer exceeds the MariaDB TEXT byte limit")
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=utc_now())
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id is not None
            or job.reply_message_id is not None
        ):
            raise JobLeaseLost("native answer job binding is no longer active")
        if job.answer_reason in ASSISTANT_TURN_REASONS:
            raise JobConflict("an assistant turn is never answered by the model")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if job.answer_content is not None and (
            job.answer_content != content
            or job.answer_content_digest != digest
            or job.answer_reason not in {None, answer_decision.outcome}
            or job.answer_decision_json not in {None, answer_decision.canonical_json}
        ):
            raise JobConflict("native answer is already bound to different content")
        job.answer_content = content
        job.answer_content_digest = digest
        job.answer_reason = answer_decision.outcome
        job.answer_decision_json = answer_decision.canonical_json
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = utc_now()
        return job

    def persist_native_assistant_answer_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        content: str,
        answer_decision: NativeAnswerDecision,
        course_selection: CourseSelectionState | None,
        clear_library_binding: bool = False,
    ) -> RagChatJob:
        """Store a fixed assistant reply and the course choice it made, together.

        M13 T15: a course command (``/مواد``, ``/مادة 2``...) or a notice that a
        chosen course was withdrawn is answered without retrieval or a model,
        like a clarification: straight from ``processing`` to ``answered``.
        ``course_selection`` (``None``: unchanged) is written to the
        conversation state in the *same* transaction, so a stored reply always
        matches the stored choice and a retried job cannot apply it twice.
        ``answer_reason`` is ``assistant_command`` (the column has no CHECK);
        the decision is the model-free ``clarification`` shape.
        """

        validate_access_user_id(access.user_id)
        if (
            not isinstance(answer_decision, NativeAnswerDecision)
            or answer_decision.outcome != "clarification"
            or answer_decision.source_count != 0
        ):
            raise ValueError("assistant native answer requires a model-free decision")
        if course_selection is not None and not isinstance(course_selection, CourseSelectionState):
            raise ValueError("course_selection must be a CourseSelectionState")
        if not isinstance(clear_library_binding, bool) or (clear_library_binding and course_selection is None):
            raise ValueError("clear_library_binding requires a course selection")
        validate_text_content(content)
        if len(content.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError("answer exceeds the MariaDB TEXT byte limit")
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=utc_now())
        if (
            job.kind != "answer"
            or job.owner_user_id != access.user_id
            or job.chat_id is not None
            or job.reply_message_id is not None
        ):
            raise JobLeaseLost("native answer job binding is no longer active")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if job.answer_content is not None and (
            job.answer_content != content
            or job.answer_content_digest != digest
            or job.answer_reason not in {None, *ASSISTANT_TURN_REASONS}
            or job.answer_decision_json not in {None, answer_decision.canonical_json}
        ):
            raise JobConflict("native answer is already bound to different content")
        if course_selection is not None:
            ChatMemoryRepository(self._session).set_course_selection(
                access=access,
                state_id=deterministic_native_conversation_state_id(job.site, job.channel_id),
                site=job.site,
                channel_id=job.channel_id,
                selection=course_selection,
                clear_library_binding=clear_library_binding,
            )
        job.answer_content = content
        job.answer_content_digest = digest
        job.answer_reason = ASSISTANT_TURN_ANSWER_REASON
        job.answer_decision_json = answer_decision.canonical_json
        job.state = "answered"
        job.lease_expires_at = None
        job.failure_kind = None
        job.updated_at = utc_now()
        return job

    def load_course_selection(
        self, *, access: StudentAccessContext, site: str, channel_id: str,
    ) -> CourseSelectionState:
        """The courses this conversation chose by chat command (M13 T15)."""

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        return ChatMemoryRepository(self._session).get_course_selection(access=access, site=site, channel_id=channel_id)

    def preselect_course(
        self, *, access: StudentAccessContext, site: str, channel_id: str, course_key: str,
    ) -> CourseSelectionState:
        """Choose one course for a conversation, as ``/مادة`` would (M13 T16).

        Written by the LMS course button for the student's assistant DM: the
        conversation then answers from ``course_key`` (a menu key the caller
        already proved is selectable for this student).  The stored menu
        snapshot is kept, so a number the student was shown keeps its
        meaning; the material binding is left alone, exactly as a change of
        course by command leaves it (the next question opens a new epoch
        through its scope digest).  Idempotent.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        memory = ChatMemoryRepository(self._session)
        state_id = deterministic_native_conversation_state_id(site, channel_id)
        row = memory.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
        )
        current = CourseSelectionState.from_json(row.rag_library_course_selection)
        # M13 T20: a new course choice drops chosen books, as ``/مادة``
        # does; both menu snapshots and what a bare number means are kept.
        # Student-modes plan 2026-11-09 (owner): the button's course replaces
        # every earlier choice -- lessons and files of another course too.
        selection = _dataclass_replace(current, selected=(course_key,), books=(), lessons=(), files=())
        memory.set_course_selection(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
            selection=selection, clear_library_binding=False,
        )
        return selection

    def clear_preselected_course(
        self, *, access: StudentAccessContext, site: str, channel_id: str,
    ) -> CourseSelectionState:
        """Forget the course the LMS button chose for a conversation (M13 T16).

        The button always makes the assistant DM reflect the page it was
        pressed on: from a page that is not a course the student may pick, it
        clears the DM's choice, so a new AI thread stops inheriting a course
        the student left (or cancelled).  Only ``selected`` and ``books`` are
        emptied; the menu snapshots and the material binding are left alone, exactly as
        :meth:`preselect_course` leaves them.  Nothing is written -- and no
        state row is created -- when nothing is chosen.  Idempotent.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        memory = ChatMemoryRepository(self._session)
        current = memory.get_course_selection(access=access, site=site, channel_id=channel_id)
        if not current.selected and not current.books and not current.lessons and not current.files:
            return current
        state_id = deterministic_native_conversation_state_id(site, channel_id)
        row = memory.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
        )
        current = CourseSelectionState.from_json(row.rag_library_course_selection)
        # M13 T20: chosen books go too, as ``/الغاء`` clears them; both menu
        # snapshots are kept.
        cleared = _dataclass_replace(current, selected=(), books=(), lessons=(), files=())
        memory.set_course_selection(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
            selection=cleared, clear_library_binding=False,
        )
        return cleared

    def inherit_course_selection(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        parent_channel_id: str,
        clear_parent: bool = False,
    ) -> CourseSelectionState:
        """A new AI thread starts with its parent DM's chosen courses (M13 T16).

        In the no-patch MVP every message the student sends in the assistant
        DM opens a new Raven AI thread, and the thread is the conversation.  A
        course chosen for the DM itself (the LMS course button) is therefore
        copied into a thread *on that thread's first acceptance only*: while
        the thread holds no job and has stored no choice of its own.  Only
        ``selected`` is copied (a thread has not been shown a menu, so a bare
        number stays a question).  Once the thread has a job, it is never
        seeded again -- so a thread whose inherited choice was cancelled
        (``/الغاء`` stores the empty state, SQL NULL, when there is no menu)
        stays empty when its root message is edited and accepted again.

        ``clear_parent`` (the thread's root message is ``/الغاء``, typed in
        the DM itself) also empties the DM's choice in the same transaction,
        after the copy: the thread's reply then names what was cancelled, and
        the next thread starts with no course.  The caller passes
        ``parent_channel_id`` only for the thread's root message, whose
        channel the trusted Raven resolver proved is the parent DM.  Returns
        the thread's selection after the copy.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        parent_channel_id = validate_job_source_identifier(parent_channel_id, "parent_channel_id")
        if not isinstance(clear_parent, bool):
            raise ValueError("clear_parent must be boolean")
        memory = ChatMemoryRepository(self._session)
        if parent_channel_id == channel_id:
            return memory.get_course_selection(access=access, site=site, channel_id=channel_id)
        parent = memory.get_course_selection(access=access, site=site, channel_id=parent_channel_id)
        if not parent.selected and not parent.books:
            return memory.get_course_selection(access=access, site=site, channel_id=channel_id)
        # Student-modes plan 2026-11-09 (owner): a thread answers from exactly
        # what its DM chose -- the course and its chosen lessons, files and
        # books -- not the course alone.
        inherited = self._seed_thread_course_selection(
            access=access, site=site, channel_id=channel_id, selected=parent.selected, parent=parent,
        )
        if clear_parent:
            self.clear_preselected_course(access=access, site=site, channel_id=parent_channel_id)
        return inherited

    def _seed_thread_course_selection(
        self, *, access: StudentAccessContext, site: str, channel_id: str, selected: tuple[str, ...],
        parent: CourseSelectionState | None = None,
    ) -> CourseSelectionState:
        memory = ChatMemoryRepository(self._session)
        if self._conversation_has_jobs(access=access, site=site, channel_id=channel_id):
            return memory.get_course_selection(access=access, site=site, channel_id=channel_id)
        state_id = deterministic_native_conversation_state_id(site, channel_id)
        row = memory.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
        )
        if row.rag_library_course_selection is not None:
            return CourseSelectionState.from_json(row.rag_library_course_selection)
        inherited = (
            _dataclass_replace(parent, selected=selected) if parent is not None
            else CourseSelectionState(selected=selected)
        )
        memory.set_course_selection(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
            selection=inherited, clear_library_binding=False,
        )
        return inherited

    def _conversation_has_jobs(self, *, access: StudentAccessContext, site: str, channel_id: str) -> bool:
        """Whether any job was ever accepted in this owner's conversation."""

        return bool(self._session.scalar(select(exists().where(
            RagChatJob.owner_user_id == access.user_id,
            RagChatJob.site == site,
            RagChatJob.channel_id == channel_id,
        ))))

    def assistant_turn_message_ids(
        self, *, access: StudentAccessContext, site: str, channel_id: str,
    ) -> frozenset[str]:
        """Raven messages of assistant turns: the command and its fixed reply.

        They stay visible in Raven but are not conversation content, so no
        later prompt or summary reads them back (like a failure notice).
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        rows = self._session.execute(
            select(RagChatJob.question_message_id, RagChatJob.raven_reply_message_id).where(
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.kind == "answer",
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.chat_id.is_(None),
                RagChatJob.answer_reason.in_(tuple(sorted(ASSISTANT_TURN_REASONS))),
            )
        )
        identifiers: set[str] = set()
        for question_id, reply_id in rows:
            identifiers.add(question_id)
            if isinstance(reply_id, str):
                identifiers.add(reply_id)
        return frozenset(identifiers)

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

    def load_native_answer_lms_provenance_for_delivery(self, *, job_id: UUID, lease_fence: int):
        """Read exact persisted prompt provenance; legacy absence is never an empty list."""
        if self.load_native_answer_for_delivery(job_id=job_id, lease_fence=lease_fence) is None:
            return None
        job = self._session.get(RagChatJob, job_id)
        try:
            decision = NativeAnswerDecision.from_canonical_json(job.answer_decision_json)
        except (TypeError, ValueError):
            return None
        return decision.lms_source_lessons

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
    ) -> RagChatJob:
        """Commit callback receipt and native summary intent in one transaction.

        Summary is always coalesced from the callback-confirmed source.  No
        title job is created any more (owner, 2026-11-02: no REST consumer
        shows a title); title rows already stored stay valid.
        """
        job = self.record_native_delivery_receipt(
            job_id=job_id, lease_fence=lease_fence,
            actual_raven_reply_message_id=actual_raven_reply_message_id,
        )
        if job.owner_user_id != validate_access_user_id(access.user_id):
            raise JobLeaseLost("native delivery owner is no longer active")
        if job.answer_reason in ASSISTANT_TURN_REASONS:
            # M13 T15: a command reply is not conversation content; it gets
            # no summary and never titles the conversation.
            return job
        if job.question == "":
            # B1 (2026-11-10): an image sent with no text has no words to
            # summarize (and the summary's own text check refuses "").
            return job
        if _summary_proved_unneeded(job.answer_decision_json):
            # Plan 2026-11-23, E25: the answer job proved, by an over-estimate
            # of what the summary would read, that no compaction is due yet.
            return job
        self.accept_or_coalesce_native_summary(
            access=access, job_id=summary_job_id, site=job.site, channel_id=job.channel_id,
            question_message_id=job.question_message_id, source_revision=job.source_revision, question=job.question,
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

    def native_selection_epoch_message_ids(
        self, *, access: StudentAccessContext, site: str, channel_id: str, selection_version: int,
    ) -> frozenset[str]:
        """Message IDs durably associated with one native material epoch."""
        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        if not isinstance(selection_version, int) or isinstance(selection_version, bool) or selection_version < 1:
            raise ValueError("library selection version is invalid")
        rows = self._session.execute(
            select(RagChatJob.question_message_id, RagChatJob.raven_reply_message_id).where(
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.kind == "answer",
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.chat_id.is_(None),
                RagChatJob.rag_library_selection_json.is_not(None),
                RagChatJob.rag_library_selection_version == selection_version,
            )
        )
        identifiers: set[str] = set()
        for question_id, reply_id in rows:
            identifiers.add(question_id)
            if isinstance(reply_id, str):
                identifiers.add(reply_id)
        return frozenset(identifiers)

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
        """Accept a native summary task with no projection identifiers.

        ``title`` is no longer accepted (2026-11-02); the enum value stays for
        rows stored before.
        """
        if kind != "summary":
            raise ValueError("native generation job kind must be summary")
        return self._accept(
            access=access, job_id=job_id, kind=kind, site=site, channel_id=channel_id,
            question_message_id=question_message_id, source_revision=source_revision, question=question,
            chat_id=None, reply_message_id=None, queue_limits=None,
            request_id=request_id, trace_id=trace_id, traceparent=traceparent,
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
            question_message_id = validate_job_source_identifier(question_message_id, "question_message_id")
            source_revision = _source_revision(source_revision)
            if question is not None:
                validate_text_content(question)
                if len(question.encode("utf-8")) > MAX_TEXT_BYTES:
                    raise ValueError("question exceeds the MariaDB TEXT byte limit")
            active.summary_frontier_question_id = question_message_id
            active.summary_frontier_revision = source_revision
            active.summary_frontier_question = question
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
        expected_selection_version: int | None | object = _SUMMARY_SELECTION_UNSET,
    ) -> bool:
        """CAS a native summary and resolve/coalesce its fenced auxiliary job."""
        current = utc_now()
        candidate = self._session.execute(select(
            RagChatJob.kind, RagChatJob.chat_id, RagChatJob.owner_user_id, RagChatJob.site, RagChatJob.channel_id,
        ).where(RagChatJob.id == job_id)).one_or_none()
        if candidate is None or candidate.kind != "summary" or candidate.chat_id is not None or candidate.owner_user_id != access.user_id:
            raise JobLeaseLost("native summary job is no longer active")
        state_key = canonical_raven_provenance_key(
            record_type="conversation_state", values=(access.user_id, candidate.site, candidate.channel_id, "state")
        )
        state = self._session.scalar(select(UserMemoryFact).where(
            UserMemoryFact.record_type == "conversation_state", UserMemoryFact.raven_provenance_key == state_key,
        ).with_for_update())
        if state is None:
            raise ChatNotFound("native conversation state does not exist")
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="generating", now=current)
        if job.kind != "summary" or job.chat_id is not None or job.owner_user_id != access.user_id:
            raise JobLeaseLost("native summary job is no longer active")
        updated = ChatMemoryRepository(self._session).compare_and_set_native_summary(
            access=access, site=job.site, channel_id=job.channel_id,
            expected_version=expected_version, expected_watermark_message_id=expected_watermark_message_id,
            summary=summary, summary_token_count=summary_token_count,
            watermark_message_id=watermark_message_id,
            **({} if expected_selection_version is _SUMMARY_SELECTION_UNSET else {"expected_selection_version": expected_selection_version}),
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

    def skip_native_summary_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        access: StudentAccessContext,
        expected_coalesce_version: int,
        now: datetime | None = None,
    ) -> bool:
        """Resolve a summary intent without a model call: no compaction is due.

        The summary is spent only when the unsummarized history actually needs
        compacting (``scr/integrations/raven_job_service.py``
        ``native_summary_compaction_needed``).  Below that threshold the next
        prompt still carries every unsummarized message verbatim, so nothing
        is lost by not summarizing.  No conversation state is written.  If a
        newer delivered answer coalesced into this intent meanwhile, the job
        returns to ``pending`` so the newer transcript is judged instead.
        Returns True when the intent was resolved.
        """

        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        if job.kind != "summary" or job.chat_id is not None or job.owner_user_id != access.user_id:
            raise JobLeaseLost("native summary job is no longer active")
        if job.summary_coalesce_version != expected_coalesce_version:
            job.state = "pending"
            job.lease_expires_at = None
            job.available_at = current
            job.failure_kind = None
            job.updated_at = current
            return False
        self._complete_auxiliary(job, current)
        return True

    def failure_notice_reply_message_ids(
        self, *, access: StudentAccessContext, site: str, channel_id: str,
    ) -> frozenset[str]:
        """Raven replies that are failure notices, never model answers.

        They stay visible in Raven, but they are not conversation content: a
        later prompt or summary must not read them back as assistant turns.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        rows = self._session.scalars(
            select(RagChatJob.raven_reply_message_id).where(
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.kind == "answer",
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.chat_id.is_(None),
                RagChatJob.state == "failed",
                RagChatJob.raven_reply_message_id.is_not(None),
            )
        )
        return frozenset(value for value in rows if isinstance(value, str))

    def incomplete_answer_reply_message_ids(
        self, *, access: StudentAccessContext, site: str, channel_id: str, limit: int = 20,
    ) -> frozenset[str]:
        """Raven replies of the channel's last ``limit`` answers that were stored incomplete.

        Plan 2026-11-08 A4: an answer the model stopped after its opening line
        (``answer_incomplete`` in its decision, A3) stays visible in Raven but
        never re-enters a prompt: "ok" copied one word for word (148bf2a7).
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("incomplete-answer lookup limit must be an integer from 1 through 200")
        rows = self._session.execute(
            select(RagChatJob.raven_reply_message_id, RagChatJob.answer_decision_json).where(
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.kind == "answer",
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.chat_id.is_(None),
                RagChatJob.raven_reply_message_id.is_not(None),
                RagChatJob.answer_decision_json.is_not(None),
            ).order_by(RagChatJob.accepted_at.desc(), RagChatJob.id.desc()).limit(limit)
        )
        incomplete: set[str] = set()
        for reply_id, decision_json in rows:
            if not isinstance(reply_id, str):
                continue
            try:
                decision = NativeAnswerDecision.from_canonical_json(decision_json)
            except ValueError:
                continue
            if decision.answer_incomplete is True:
                incomplete.add(reply_id)
        return frozenset(incomplete)

    def claim_next_failure_notice(
        self,
        *,
        lease_seconds: float,
        now: datetime | None = None,
        window_seconds: float = FAILURE_NOTICE_WINDOW_SECONDS,
    ) -> ClaimedRagChatJob | None:
        """Lease one terminally failed native answer whose notice is undelivered.

        The job stays ``failed`` throughout, so every status reader keeps
        reporting the truth; only the lease fence and deadline move.  A
        notice is due while ``raven_reply_message_id`` is still empty, the
        failure is recent (``completed_at`` inside the window), its retry
        time has come, and no other worker holds a live notice lease.
        """

        current = _now(now)
        expires = _lease_deadline(now=current, lease_seconds=lease_seconds)
        if not isinstance(window_seconds, (int, float)) or not 0 < window_seconds <= 86_400:
            raise ValueError("failure notice window is invalid")
        oldest = current - timedelta(seconds=window_seconds)
        job = self._session.scalar(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.state == "failed",
                RagChatJob.raven_reply_message_id.is_(None),
                RagChatJob.question.is_not(None),
                RagChatJob.question_digest.is_not(None),
                RagChatJob.failure_kind.is_not(None),
                RagChatJob.failure_kind.not_in(FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS),
                RagChatJob.completed_at.is_not(None),
                RagChatJob.completed_at > oldest,
                RagChatJob.available_at <= current,
                or_(RagChatJob.lease_expires_at.is_(None), RagChatJob.lease_expires_at <= current),
            )
            .order_by(RagChatJob.completed_at.asc(), RagChatJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            return None
        job.lease_fence += 1
        job.lease_expires_at = expires
        job.updated_at = current
        return self._claimed(job)

    def _failure_notice_lease(self, *, job_id: UUID, lease_fence: int, now: datetime) -> RagChatJob:
        validate_uuid(job_id, "job_id")
        if lease_fence <= 0:
            raise ValueError("lease_fence must be positive")
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if (
            job is None
            or job.kind != "answer"
            or job.chat_id is not None
            or job.state != "failed"
            or job.raven_reply_message_id is not None
            or job.lease_fence != lease_fence
            or job.lease_expires_at is None
            or job.lease_expires_at <= now
        ):
            raise JobLeaseLost("failure notice lease is no longer active")
        return job

    def record_failure_notice_receipt(
        self, *, job_id: UUID, lease_fence: int, raven_reply_message_id: str, now: datetime | None = None,
    ) -> None:
        """Bind the callback-confirmed Raven name; the job stays ``failed``."""

        current = _now(now)
        reply_id = validate_job_source_identifier(raven_reply_message_id, "raven_reply_message_id")
        job = self._failure_notice_lease(job_id=job_id, lease_fence=lease_fence, now=current)
        job.raven_reply_message_id = reply_id
        job.lease_expires_at = None
        job.updated_at = current

    def reschedule_failure_notice(
        self, *, job_id: UUID, lease_fence: int, delay_seconds: float, now: datetime | None = None,
    ) -> None:
        """Retry a notice the bridge could not take yet, inside the window."""

        current = _now(now)
        job = self._failure_notice_lease(job_id=job_id, lease_fence=lease_fence, now=current)
        job.lease_expires_at = None
        job.available_at = _delay_deadline(now=current, delay_seconds=delay_seconds)
        job.updated_at = current

    def abandon_failure_notice(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        now: datetime | None = None,
        window_seconds: float = FAILURE_NOTICE_WINDOW_SECONDS,
    ) -> None:
        """Stop for good after a terminal bridge refusal (stale or gone source).

        The retry time is moved to the end of the notice window, which no
        claim can reach: by then ``completed_at`` is outside it.  This needs
        no extra column, and the failure itself is left exactly as recorded.
        """

        current = _now(now)
        job = self._failure_notice_lease(job_id=job_id, lease_fence=lease_fence, now=current)
        job.lease_expires_at = None
        job.available_at = normalize_utc(job.completed_at) + timedelta(seconds=window_seconds)
        job.updated_at = current

    def claim_next_generation(
        self,
        *,
        lease_seconds: float,
        now: datetime | None = None,
        native_only: bool = True,
    ) -> ClaimedRagChatJob | None:
        """Lease one pending/pre-dispatch-crashed native job using a monotonically fenced row."""

        _require_native_only(native_only)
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
        # context.  An ``uncertain`` answer never blocks: it is never claimed
        # again and has no reply to wait for, exactly like a ``failed`` one.
        blocking_answer_states = {"pending", "processing", "generating"}
        # The predicate stays candidate-scoped (``RagChatJob.chat_id IS NULL``)
        # exactly as it was written for mixed claims; since the projection
        # claim was retired every candidate is native, so the native receipt
        # barrier always applies.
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
        provenance = RagChatJob.chat_id.is_(None)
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
                # Title jobs are no longer claimed (2026-11-02); a stored
                # pending title row simply stays unclaimed.
                .where(eligible, provenance, RagChatJob.kind == "summary")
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
        # A queue wait's kind survives the claim: the next dispatcher reads it
        # back (``ClaimedRagChatJob.failure_kind``) as durable proof the job
        # has already waited, whichever process or restart claims it.  It is
        # cleared once the job runs (``mark_generation_started``) or replaced
        # when it ends; any other kind is a previous attempt's and is cleared.
        # Only a *model* wait (``MODEL_WAIT_FAILURE_KINDS``) makes the next
        # readiness probe demand proof; ``file_staging`` never probes the GPU.
        if job.failure_kind not in QUEUE_WAIT_FAILURE_KINDS:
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

    def fail_native_library_pre_dispatch_if_deadline_exhausted(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        accepted_deadline: datetime,
        now: datetime | None = None,
    ) -> bool:
        """Fail one selected-library job before provider work at its fixed deadline.

        ``accepted_deadline`` is derived from the immutable accepted timestamp,
        rather than a claim/retry timestamp.  A restart or known pre-dispatch
        retry therefore cannot grant a second end-to-end window.
        """

        if not isinstance(accepted_deadline, datetime) or accepted_deadline.tzinfo is None:
            raise ValueError("accepted deadline is invalid")
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        if normalize_utc(current) < normalize_utc(accepted_deadline):
            return False
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = "native_library_e2e_deadline_exceeded"
        job.completed_at = current
        job.updated_at = current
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
        decision = _native_answer_decision_from_job(job)
        return OwnedAnswerJobStatus(
            id=job.id,
            state=job.state,
            failure_kind=job.failure_kind,
            updated_at=job.updated_at,
            answer_decision=decision,
        )

    def get_owned_native_answer_decision_for_reply(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        raven_reply_message_id: str,
    ) -> NativeReplyAnswerDecisionStatus:
        """Return terminal state for one exact owned Raven assistant reply.

        This never falls back to a channel's latest answer. A UI can use
        ``pending`` only for a job already bound to the same reply; the brief
        pre-receipt race has no durable reply binding and stays ``none`` here.
        """

        validate_access_user_id(access.user_id)
        site = validate_job_site(site)
        channel_id = validate_job_source_identifier(channel_id, "channel_id")
        raven_reply_message_id = validate_job_source_identifier(
            raven_reply_message_id, "raven_reply_message_id"
        )
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.owner_user_id == access.user_id,
                RagChatJob.site == site,
                RagChatJob.channel_id == channel_id,
                RagChatJob.raven_reply_message_id == raven_reply_message_id,
            )
        )
        if job is None:
            return NativeReplyAnswerDecisionStatus(state="none", answer_decision=None)
        if job.state == "failed":
            # A failed answer's reply slot holds only its failure notice.  It
            # is terminal and has no decision, so a UI must not poll it.
            return NativeReplyAnswerDecisionStatus(state="none", answer_decision=None)
        if job.state != "delivered":
            return NativeReplyAnswerDecisionStatus(state="pending", answer_decision=None)
        return NativeReplyAnswerDecisionStatus(
            state="available",
            answer_decision=_native_answer_decision_from_job(job),
        )

    def mark_generation_started(
        self, *, job_id: UUID, lease_fence: int, now: datetime | None = None
    ) -> None:
        """Fence the point after which a lost worker must never regenerate."""

        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=now)
        job.state = "generating"
        job.generation_started_at = _now(now)
        # The job runs: it is no longer waiting for the model or a file.
        if job.failure_kind in QUEUE_WAIT_FAILURE_KINDS:
            job.failure_kind = None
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

    def list_open_native_answers(
        self, *, site: str, accepted_before: datetime, limit: int = 100
    ) -> list[OpenNativeAnswer]:
        """Open native answers of one site accepted before ``accepted_before``, oldest first (WS2).

        Read-only; the Raven inbox reconciler re-posts their placeholders and
        cancels the ones whose question Raven no longer has.  Mobile jobs
        (``scr/shared/mobile_channel.py``, WS3) are never listed: they have no
        Raven question to re-check and no "⏳" to re-post.
        """

        site = validate_job_site(site)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._session.scalars(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.site == site,
                RagChatJob.state.in_(OPEN_NATIVE_ANSWER_STATES),
                RagChatJob.accepted_at <= normalize_utc(accepted_before).replace(tzinfo=None),
                # WS3: a mobile job has no Raven question or placeholder.
                RagChatJob.channel_id.not_like(MOBILE_CHANNEL_PREFIX + "%"),
            )
            .order_by(RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .limit(limit)
        ).all()
        return [_open_native_answer(row) for row in rows]

    def list_native_answers_waiting_for_model(self, *, site: str, limit: int = 100) -> list[OpenNativeAnswer]:
        """Raven answers waiting for a cold model right now, oldest first (B3, 2026-11-05).

        An answer the dispatcher requeued because the model was starting keeps
        ``failure_kind=model_cold_start`` through its next claims and loses it
        the moment generation starts (``mark_generation_started``), so a row
        listed here has not begun to generate and has no final answer yet.
        Only ``pending``/``processing`` rows qualify.  Mobile jobs are never
        listed (they have no "⏳" to edit).  Read-only.
        """

        site = validate_job_site(site)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._session.scalars(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.site == site,
                RagChatJob.state.in_(_WAITING_FOR_MODEL_STATES),
                RagChatJob.failure_kind == MODEL_COLD_START_FAILURE_KIND,
                RagChatJob.channel_id.not_like(MOBILE_CHANNEL_PREFIX + "%"),
            )
            .order_by(RagChatJob.accepted_at.asc(), RagChatJob.id.asc())
            .limit(limit)
        ).all()
        return [_open_native_answer(row) for row in rows]

    def is_waiting_for_model(self, *, job_id: UUID) -> bool:
        """Whether one answer is still waiting for a cold model (re-read just before a notice edit)."""

        row = self._session.get(RagChatJob, job_id)
        return (
            row is not None and row.state in _WAITING_FOR_MODEL_STATES
            and row.failure_kind == MODEL_COLD_START_FAILURE_KIND
        )

    def count_open_jobs(self) -> int:
        """Jobs a worker can still do: the GPU backlog (plan 2026-11-10, phase 3.2).

        The same predicate as the acceptance limit, so the scale-out reads the
        queue exactly as acceptance counts it.
        """

        count = self._session.scalar(
            select(func.count()).select_from(RagChatJob).where(RagChatJob.state.not_in(QUEUE_CAPACITY_FREE_STATES))
        )
        return int(count or 0)

    def count_student_questions_since(self, *, owner_user_id: str, since: datetime) -> int:
        """The student's questions accepted since ``since``, both channels together (R5, 2026-11-05).

        Every answer job counts -- Raven and mobile, whatever its state --
        except an assistant turn (a course command, or a fixed reply decided
        at acceptance: ``ASSISTANT_TURN_REASONS``), which is not a question.
        Served by ``ix_rag_chat_jobs_owner_accepted``.
        """

        owner_user_id = validate_access_user_id(owner_user_id)
        count = self._session.scalar(
            select(func.count()).select_from(RagChatJob).where(
                RagChatJob.owner_user_id == owner_user_id,
                RagChatJob.kind == "answer",
                RagChatJob.accepted_at >= normalize_utc(since).replace(tzinfo=None),
                or_(RagChatJob.answer_reason.is_(None), RagChatJob.answer_reason.not_in(ASSISTANT_TURN_REASONS)),
            )
        )
        return int(count or 0)

    def answer_job_exists(self, *, job_id: UUID) -> bool:
        """Whether the answer job of this id was already accepted (a re-read question is not a new one)."""

        return self._session.get(RagChatJob, job_id) is not None

    def list_silent_native_failures(
        self, *, site: str, completed_after: datetime, limit: int = 100
    ) -> list[OpenNativeAnswer]:
        """Recently failed native answers that never get a failure notice (WS2).

        The kinds in ``FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS`` (edited, deleted,
        cancelled) with no reply recorded.  In ``RAVEN_INTEGRATION_MODE=rest``
        such a job may have left its "⏳" placeholder in Raven; the inbox
        reconciler replaces it with the fixed superseded text.  Read-only.
        """

        site = validate_job_site(site)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self._session.scalars(
            select(RagChatJob)
            .where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.site == site,
                RagChatJob.state == "failed",
                RagChatJob.raven_reply_message_id.is_(None),
                RagChatJob.failure_kind.in_(FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS),
                RagChatJob.completed_at > normalize_utc(completed_after).replace(tzinfo=None),
                # WS3: a mobile job has no Raven question or placeholder.
                RagChatJob.channel_id.not_like(MOBILE_CHANNEL_PREFIX + "%"),
            )
            .order_by(RagChatJob.completed_at.asc(), RagChatJob.id.asc())
            .limit(limit)
        ).all()
        return [_open_native_answer(row) for row in rows]

    def cancel_native_answer_for_deleted_source(self, *, job_id: UUID, now: datetime | None = None) -> bool:
        """Cancel an open native answer whose Raven question was deleted (WS2).

        Only an unclaimed ``pending`` job (no live lease) or an ``uncertain``
        one is cancelled: it becomes ``failed`` with ``failure_kind=cancelled``,
        which no failure notice follows.  A job a worker holds is left alone;
        its delivery revalidates the question and ends it terminally.
        """

        validate_uuid(job_id, "job_id")
        current = _now(now)
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if (
            job is None
            or job.kind != "answer"
            or job.chat_id is not None
            or job.state not in _CANCELLABLE_FOR_DELETED_SOURCE
            or (job.state == "pending" and job.lease_expires_at is not None and job.lease_expires_at > current)
        ):
            return False
        job.state = "failed"
        job.lease_expires_at = None
        job.failure_kind = "cancelled"
        job.completed_at = current
        job.updated_at = current
        return True

    def list_uncertain_answers(self, *, limit: int = 100) -> list[UncertainAnswerJob]:
        """Every ``uncertain`` native answer, oldest first, with no student text.

        Read-only.  ``uncertain_since`` is ``updated_at``: both transitions
        into ``uncertain`` (``mark_ambiguous_failure`` and
        ``quarantine_expired_generations``) stamp it, and nothing writes an
        uncertain row again except a transition out of it.
        """

        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("limit must be between 1 and 1000")
        later = aliased(RagChatJob)
        waiting = (
            select(func.count())
            .select_from(later)
            .where(
                later.kind == "answer",
                later.owner_user_id == RagChatJob.owner_user_id,
                later.site == RagChatJob.site,
                later.channel_id == RagChatJob.channel_id,
                later.chat_id.is_(None),
                later.state == "pending",
                or_(
                    later.accepted_at > RagChatJob.accepted_at,
                    and_(later.accepted_at == RagChatJob.accepted_at, later.id > RagChatJob.id),
                ),
            )
            .correlate(RagChatJob)
            .scalar_subquery()
        )
        rows = self._session.execute(
            select(
                RagChatJob.id,
                RagChatJob.site,
                RagChatJob.channel_id,
                RagChatJob.failure_kind,
                RagChatJob.accepted_at,
                RagChatJob.updated_at,
                waiting,
            )
            .where(RagChatJob.kind == "answer", RagChatJob.chat_id.is_(None), RagChatJob.state == "uncertain")
            .order_by(RagChatJob.updated_at.asc(), RagChatJob.id.asc())
            .limit(limit)
        )
        return [
            UncertainAnswerJob(
                job_id=row[0],
                site=row[1],
                channel_id=row[2],
                failure_kind=row[3],
                accepted_at=normalize_utc(row[4]),
                uncertain_since=normalize_utc(row[5]),
                waiting_jobs=int(row[6] or 0),
            )
            for row in rows
        ]

    def resolve_uncertain_answer_by_operator(
        self,
        *,
        job_id: UUID,
        min_age_seconds: float = OPERATOR_UNCERTAIN_MIN_AGE_SECONDS,
        now: datetime | None = None,
    ) -> UncertainResolution:
        """Fail one stale ``uncertain`` native answer so its thread moves again.

        The same terminal shape as ``fail_generation_terminal`` and
        ``cancel_uncertain_answer``: ``failed``, no lease, ``completed_at``
        now.  The recorded ``failure_kind`` is kept (it is the real reason,
        and it chooses the notice text), ``available_at`` becomes now so the
        dispatcher's failure-notice claim takes it inside its window, and the
        lease fence moves so any worker that still holds an older fence loses
        it.  The row is locked first, and it must still be ``uncertain``, have
        been so for at least ``min_age_seconds`` (never below
        ``OPERATOR_UNCERTAIN_MIN_AGE_SECONDS``).

        A job that does hold durable answer text whose digest verifies is not
        failed: the persisted-answer reconciler runs only for a job a worker
        has leased, and an ``uncertain`` job is never leased, so nobody else
        would ever deliver it.  It gets the reconciler's own transition here
        (``answered``, no lease, ``failure_kind`` cleared), plus a new fence
        and ``available_at`` now, so the dispatcher's delivery claim takes it
        (outcome ``answer_recovered``).  Text whose digest does not verify is
        never delivered by anyone, so that job is failed like any other.
        Nothing else is touched: no model call, no regeneration.
        """

        validate_uuid(job_id, "job_id")
        if (
            isinstance(min_age_seconds, bool)
            or not isinstance(min_age_seconds, (int, float))
            or not OPERATOR_UNCERTAIN_MIN_AGE_SECONDS <= min_age_seconds <= 30 * 86_400
        ):
            raise ValueError(
                f"min_age_seconds must be between {OPERATOR_UNCERTAIN_MIN_AGE_SECONDS} and {30 * 86_400}"
            )
        current = _now(now)
        job = self._session.scalar(
            select(RagChatJob)
            .where(RagChatJob.id == job_id, RagChatJob.kind == "answer", RagChatJob.chat_id.is_(None))
            .with_for_update()
        )
        if job is None:
            return UncertainResolution(outcome="not_found", job_id=job_id)
        since = normalize_utc(job.updated_at)
        if job.state != "uncertain":
            return UncertainResolution(outcome="not_uncertain", job_id=job_id, failure_kind=job.failure_kind)
        if normalize_utc(current) - since < timedelta(seconds=min_age_seconds):
            return UncertainResolution(
                outcome="too_recent", job_id=job_id, failure_kind=job.failure_kind, uncertain_since=since
            )
        if self.load_native_answer_for_delivery(job_id=job_id) is not None:
            recorded_kind = job.failure_kind
            # ``reconcile_native_persisted_answer``'s transition, unfenced
            # because no lease exists to fence against.
            job.state = "answered"
            job.lease_fence += 1
            job.lease_expires_at = None
            job.failure_kind = None
            job.available_at = current
            job.updated_at = current
            return UncertainResolution(
                outcome="answer_recovered", job_id=job_id, failure_kind=recorded_kind, uncertain_since=since
            )
        job.state = "failed"
        job.lease_fence += 1
        job.lease_expires_at = None
        job.completed_at = current
        job.available_at = current
        job.updated_at = current
        notice_due = bool(
            job.failure_kind
            and job.failure_kind not in FAILURE_NOTICE_EXCLUDED_FAILURE_KINDS
            and job.question is not None
            and job.question_digest is not None
            and job.raven_reply_message_id is None
        )
        return UncertainResolution(
            outcome="resolved", job_id=job_id, failure_kind=job.failure_kind, uncertain_since=since,
            notice_due=notice_due,
        )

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

    def widen_pending_file_selection_if_fenced(
        self,
        *,
        job_id: UUID,
        lease_fence: int,
        expected_selection_digest: str,
        selection: NativeLibrarySelection,
        now: datetime | None = None,
    ) -> None:
        """B9: the files a claimed answer waited for are ready -- widen its selection.

        Under the claim's lease fence: the job must still wait for files and
        still carry the selection the caller widened (``expected_selection_digest``).
        The wider ``selection`` is stored with its own digest (the acceptance
        digest), the pending keys are cleared, and nothing else changes: the
        conversation's material binding (``rag_library_selection_version``)
        stays, because the files belong to this question only.
        """

        if not isinstance(selection, NativeLibrarySelection):
            raise ValueError("selection must be a NativeLibrarySelection")
        require_single_course(selection)
        current = _now(now)
        job = self._active_lease(job_id=job_id, lease_fence=lease_fence, state="processing", now=current)
        if (
            job.kind != "answer"
            or job.pending_file_keys_json is None
            or job.rag_library_selection_digest != expected_selection_digest
        ):
            raise JobConflict("the waiting files' selection changed")
        job.rag_library_selection_json = selection.canonical_json
        job.rag_library_selection_digest = selection.digest
        job.pending_file_keys_json = None
        job.updated_at = current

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
        self, *, lease_seconds: float, now: datetime | None = None, native_only: bool = True
    ) -> ClaimedRagChatJob | None:
        """Lease persisted native-answer delivery only; this never dispatches a model call."""

        _require_native_only(native_only)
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
        provenance = RagChatJob.chat_id.is_(None)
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
            # No persisted answer can be inferred for an expired generation:
            # a native answer is only ever recorded through the fenced
            # persist call, which leaves ``generating`` first.  (The
            # projection lookup that used to run here read the dropped
            # ``chats``/``messages`` tables and was retired on 2026-10-06.)
            job.state = "uncertain"
            job.failure_kind = "generation_lease_expired"
            job.lease_expires_at = None
            job.updated_at = current
        return len(jobs)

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
        # The limits bound work the dispatcher can still do.  An ``uncertain``
        # job is quarantined: no worker ever claims it, so it holds no queue,
        # model or worker capacity.  Counted, it held the slot forever --
        # an ``uncertain`` summary has no way out at all (the operator tool
        # resolves answers only), and 7 of them left the test student one
        # slot, so a second open question was refused with 503 (2026-11-10).
        nonterminal = RagChatJob.state.not_in(QUEUE_CAPACITY_FREE_STATES)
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
        rag_library_selection_json: str | None = None,
        rag_library_selection_digest: str | None = None,
        rag_library_selection_version: int | None = None,
        pending_file_keys_json: str | None = None,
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
            or job.rag_library_selection_json != rag_library_selection_json
            or job.rag_library_selection_digest != rag_library_selection_digest
            or job.rag_library_selection_version != rag_library_selection_version
            or job.pending_file_keys_json != pending_file_keys_json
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

    @staticmethod
    def _complete_auxiliary(job: RagChatJob, current: datetime) -> None:
        if job.kind not in {"title", "summary"}:
            raise ValueError("only title and summary jobs finish without delivery")
        job.state = "delivered"
        job.lease_expires_at = None
        job.completed_at = current
        job.updated_at = current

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
            question_message_id=job.summary_frontier_question_id or job.question_message_id if job.kind == "summary" else job.question_message_id,
            source_revision=job.summary_frontier_revision if job.kind == "summary" and job.summary_frontier_question_id is not None else job.source_revision,
            question=job.summary_frontier_question if job.kind == "summary" and job.summary_frontier_question_id is not None else job.question,
            question_digest=(hashlib.sha256(job.summary_frontier_question.encode("utf-8")).hexdigest()
                             if job.kind == "summary" and job.summary_frontier_question_id is not None and job.summary_frontier_question is not None
                             else job.question_digest),
            request_id=job.request_id,
            trace_id=job.trace_id,
            traceparent=job.traceparent,
            rag_library_selection_json=job.rag_library_selection_json,
            rag_library_selection_digest=job.rag_library_selection_digest,
            rag_library_selection_version=job.rag_library_selection_version,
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
            failure_kind=job.failure_kind,
            answer_reason=job.answer_reason,
            pending_file_keys_json=job.pending_file_keys_json,
        )


def _same_accepted_selection(
    job: RagChatJob,
    library_selection: NativeLibrarySelection | None,
    *,
    selection_json: str | None,
    selection_digest: str | None,
    pending_json: str | None,
    pending_file_keys: tuple[str, ...],
) -> bool:
    """Whether a replayed acceptance names the selection ``job`` was accepted with.

    B9: once the dispatcher has widened a waiting job with its ready files
    (``widen_pending_file_selection_if_fenced``: keys cleared, selection
    wider), the same question replayed with the same keys is still the same
    job, not a conflict.
    """

    if (
        job.rag_library_selection_json == selection_json
        and job.rag_library_selection_digest == selection_digest
        and job.pending_file_keys_json == pending_json
    ):
        return True
    if pending_json is None or job.pending_file_keys_json is not None or library_selection is None:
        return False
    if job.rag_library_selection_json is None:
        return False
    try:
        stored = NativeLibrarySelection.from_canonical_json(job.rag_library_selection_json)
    except ValueError:
        return False
    return stored.digest == job.rag_library_selection_digest and is_widened_selection(
        stored, library_selection, pending_keys=pending_file_keys,
    )


#: The longest wait for an acceptance quota lock (``RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS``).
MAX_ACCEPT_LOCK_WAIT_SECONDS = 120.0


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
        library_selection: NativeLibrarySelection | None = None,
        assistant_turn: bool = False,
        image_needs_course: bool = False,
        pending_file_keys: tuple[str, ...] = (),
        lock_wait_seconds: float = 0.0,
        question_quota: StudentQuestionQuota | None = None,
    ) -> RagChatJob:
        """Run native acceptance under the student's advisory quota lock.

        ``lock_wait_seconds`` (``RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS``, capacity
        plan 2026-11-09) is how long the lock is waited for inside MariaDB;
        ``0`` is the earlier zero wait.  A lock still held after the wait is
        a busy queue (``JobQueueFull``), exactly as before.

        Only the student's own lock is taken (2026-11-10).  A second,
        server-wide lock used to serialise every acceptance of every student
        just to make the global queue limit exact; on production that line
        held a 3500-question burst at ~15 acceptances a second (235 s), the
        global mutex in admission control.  The student's limit stays exact
        (its lock); the global limit is checked in the same transaction
        without the mutex, so it can be passed by at most the acceptances
        running at that moment (the API's threads), far below a limit of
        thousands that exists only to bound the queue.
        """

        if question_quota is not None and not isinstance(question_quota, StudentQuestionQuota):
            raise ValueError("question_quota must be StudentQuestionQuota")
        if isinstance(lock_wait_seconds, bool) or not 0 <= float(lock_wait_seconds) <= MAX_ACCEPT_LOCK_WAIT_SECONDS:
            raise ValueError("lock_wait_seconds must be between 0 and 120")
        names = self._lock_names(access.user_id)
        connection = self._engine.connect()
        acquired: list[str] = []
        try:
            for name in names:
                locked = connection.execute(
                    text("SELECT GET_LOCK(:name, :wait)"), {"name": name, "wait": float(lock_wait_seconds)}
                ).scalar_one()
                if locked != 1:
                    raise JobQueueFull("rag chat queue is busy")
                acquired.append(name)
            connection.commit()
            # Concurrent acceptances of different students meet in InnoDB's
            # gap locks (look-up-then-insert under REPEATABLE READ): one is
            # the deadlock victim (1213), rolled back with its savepoint.  The
            # transaction is idempotent (fixed ``job_id``; an existing job is
            # returned), so it runs again while the student's lock is held.
            for attempt in range(ACCEPT_CONFLICT_RETRIES + 1):
                try:
                    with self._session_factory(bind=connection) as session:
                        with session.begin():
                            repository = RagChatJobRepository(session)
                            if (question_quota is not None and not assistant_turn
                                    and not repository.answer_job_exists(job_id=job_id)
                                    and repository.count_student_questions_since(
                                        owner_user_id=access.user_id,
                                        since=question_quota.since,
                                    ) >= question_quota.limit):
                                raise StudentQuestionQuotaExceeded("student question limit reached")
                            return repository.accept_native_answer_in_transaction(
                                access=access, job_id=job_id, site=site, channel_id=channel_id,
                                question_message_id=question_message_id, source_revision=source_revision,
                                question=question, question_digest=question_digest,
                                raven_reply_message_id=raven_reply_message_id,
                                global_queue_limit=global_queue_limit, owner_queue_limit=owner_queue_limit,
                                request_id=request_id, trace_id=trace_id, traceparent=traceparent,
                                library_selection=library_selection, assistant_turn=assistant_turn,
                                image_needs_course=image_needs_course, pending_file_keys=pending_file_keys,
                            )
                except Exception as error:
                    if transient_db_errno(error) is None or attempt == ACCEPT_CONFLICT_RETRIES:
                        raise
                    with suppress(Exception):
                        connection.rollback()
                    time.sleep(ACCEPT_CONFLICT_BACKOFF_SECONDS * (2 ** attempt) * (0.5 + random.random()))
            raise AssertionError("unreachable")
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
    def _lock_names(self, owner_user_id: str) -> tuple[str]:
        # MySQL advisory locks are server-wide. Hash the schema/user so raw
        # tenant identity never enters a lock name or a diagnostic.  The
        # student's lock only: see ``accept_native_answer`` on the global one.
        schema = self._engine.url.database or "default"
        schema_hash = hashlib.sha256(schema.encode("utf-8")).hexdigest()[:16]
        owner_hash = hashlib.sha256(owner_user_id.encode("utf-8")).hexdigest()[:32]
        return (f"rj:{schema_hash}:owner:{owner_hash}",)


@dataclass(frozen=True)
class NativeAcceptedJob:
    id: UUID
    state: str
    raven_reply_message_id: str | None


@dataclass(frozen=True)
class SummarySaveRetrySettings:
    """Bound retrying only the summary-save database transaction."""
    retries: int = 5
    backoff_seconds: float = 0.02

    def __post_init__(self) -> None:
        if isinstance(self.retries, bool) or not isinstance(self.retries, int) or not 0 <= self.retries <= 10:
            raise ValueError("summary save retries must be 0..10")
        if isinstance(self.backoff_seconds, bool) or not isinstance(self.backoff_seconds, (int, float)) or not 0 <= self.backoff_seconds <= 1:
            raise ValueError("summary save backoff must be 0..1 seconds")


class RagChatJobNativeStore:
    """Native-only job facade; it never creates or queries Chat/Message rows."""

    def __init__(self, session_factory, *, summary_retry: SummarySaveRetrySettings | None = None) -> None:
        self._session_factory = session_factory
        self._summary_retry = summary_retry or SummarySaveRetrySettings()
        self._acceptance = RagChatJobAcceptanceCoordinator(session_factory)

    def accept_native_answer(self, **kwargs) -> NativeAcceptedJob:
        job = self._acceptance.accept_native_answer(**kwargs)
        return NativeAcceptedJob(job.id, job.state, job.raven_reply_message_id)

    def persist_native_answer_if_fenced(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_native_answer_if_fenced(**kwargs)

    def persist_native_no_context_answer_if_fenced(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_native_no_context_answer_if_fenced(**kwargs)

    def load_native_answer_lms_provenance_for_delivery(self, **kwargs):
        with self._session_factory() as session:
            return RagChatJobRepository(session).load_native_answer_lms_provenance_for_delivery(**kwargs)

    def load_native_answer_for_delivery(self, **kwargs) -> str | None:
        with self._session_factory() as session:
            return RagChatJobRepository(session).load_native_answer_for_delivery(**kwargs)

    def reconcile_native_persisted_answer(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).reconcile_native_persisted_answer(**kwargs)

    def fail_native_library_pre_dispatch_if_deadline_exhausted(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).fail_native_library_pre_dispatch_if_deadline_exhausted(**kwargs)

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

    def native_selection_epoch_message_ids(self, **kwargs) -> frozenset[str]:
        with self._session_factory() as session:
            return RagChatJobRepository(session).native_selection_epoch_message_ids(**kwargs)

    def accept_native_generation_job(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_native_generation_job(**kwargs)

    def accept_or_coalesce_native_summary(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).accept_or_coalesce_native_summary(**kwargs)

    def complete_native_summary_if_fenced(self, **kwargs) -> bool:
        for attempt in range(self._summary_retry.retries + 1):
            try:
                with self._session_factory() as session:
                    with session.begin():
                        return RagChatJobRepository(session).complete_native_summary_if_fenced(**kwargs)
            except Exception as error:
                if transient_db_errno(error) is None or attempt == self._summary_retry.retries:
                    raise
                time.sleep(self._summary_retry.backoff_seconds * (2 ** attempt) * (0.5 + random.random()))
        raise AssertionError("unreachable")

    def invalidate_native_summary_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).invalidate_native_summary_if_fenced(**kwargs)

    def skip_native_summary_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).skip_native_summary_if_fenced(**kwargs)

    def failure_notice_reply_message_ids(self, **kwargs) -> frozenset[str]:
        with self._session_factory() as session:
            return RagChatJobRepository(session).failure_notice_reply_message_ids(**kwargs)

    def incomplete_answer_reply_message_ids(self, **kwargs) -> frozenset[str]:
        with self._session_factory() as session:
            return RagChatJobRepository(session).incomplete_answer_reply_message_ids(**kwargs)

    def history_excluded_reply_message_ids(
        self, *, access: StudentAccessContext, site: str, channel_id: str, incomplete_limit: int,
    ) -> frozenset[str]:
        """Failure notices, assistant turns and incomplete answers of a channel, in one session.

        Capacity review 2026-11-09 (D1): the three lookups were three sessions,
        each a pool checkout with its pre-ping and reset rollback; together
        they are one checkout.  Same queries, same union.
        """

        with self._session_factory() as session:
            repository = RagChatJobRepository(session)
            return (
                repository.failure_notice_reply_message_ids(access=access, site=site, channel_id=channel_id)
                | repository.assistant_turn_message_ids(access=access, site=site, channel_id=channel_id)
                | repository.incomplete_answer_reply_message_ids(
                    access=access, site=site, channel_id=channel_id, limit=incomplete_limit,
                )
            )

    def persist_native_assistant_answer_if_fenced(self, **kwargs) -> RagChatJob:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).persist_native_assistant_answer_if_fenced(**kwargs)

    def load_course_selection(self, **kwargs) -> CourseSelectionState:
        with self._session_factory() as session:
            return RagChatJobRepository(session).load_course_selection(**kwargs)

    def assistant_turn_message_ids(self, **kwargs) -> frozenset[str]:
        with self._session_factory() as session:
            return RagChatJobRepository(session).assistant_turn_message_ids(**kwargs)

    def preselect_course(self, **kwargs) -> CourseSelectionState:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).preselect_course(**kwargs)

    def inherit_course_selection(self, **kwargs) -> CourseSelectionState:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).inherit_course_selection(**kwargs)

    def clear_preselected_course(self, **kwargs) -> CourseSelectionState:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).clear_preselected_course(**kwargs)


class RagChatJobWorkerStore:
    """Short transaction facade for dispatcher operations after model I/O."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def get_owned_answer_job(self, **kwargs) -> OwnedAnswerJobStatus | None:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).get_owned_answer_job(**kwargs)

    def get_owned_native_answer_decision_for_reply(self, **kwargs) -> NativeReplyAnswerDecisionStatus:
        with self._session_factory() as session:
            return RagChatJobRepository(session).get_owned_native_answer_decision_for_reply(**kwargs)

    def cancel_uncertain_answer(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return RagChatJobRepository(session).cancel_uncertain_answer(**kwargs)

    def invalidate_native_summary_if_fenced(self, **kwargs) -> bool:
        with self._session_factory() as session:
            with session.begin():
                return ChatMemoryRepository(session).invalidate_native_summary_if_fenced(**kwargs)
