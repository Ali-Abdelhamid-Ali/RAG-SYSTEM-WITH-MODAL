"""The mobile turn ledger (WS3; ``answering`` since review-fix-a).  Short transactions only.

* ``rag_mobile_assistant_turns`` (``MobileAssistantTurn``): find a turn by
  ``(owner, request_id)``, record a new one, delete one whose job was never
  accepted and page through them newest first; list a student's
  conversations in one course (M1).
* the rate limit (R5) counts the student's answer jobs on both channels
  through ``RagChatJobRepository.count_student_questions_since``.
* ``rag_chat_jobs``: the state, outcome and answer of a turn's job.

A general (course-less) turn (2026-11-10) is stored with ``course = ''``
(``GENERAL_COURSE``: the column stays NOT NULL, no migration) and read back
as ``course=None``; nothing outside this module sees the empty string.

Both tables are ``answering``'s, so this module reads no other slice.  The
turn's displayed citations join ``retrieval_results`` and the library tables
of two other slices; that read is ``citations.py`` (composition root), behind
the service's ``TurnCitationReader`` port, and ``TurnCitationRow`` below is
the DTO it answers with.  Every method opens and closes its own session;
none holds a transaction across I/O.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.exc import IntegrityError

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.base import normalize_utc
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob

__all__ = [
    "ConversationRow",
    "GENERAL_COURSE",
    "MobileTurnStore",
    "TurnCitationRow",
    "TurnExists",
    "TurnJob",
    "TurnRecord",
]


#: The stored ``course`` of a general turn (no LMS course is ever empty).
GENERAL_COURSE = ""


def _stored_course(course: str | None) -> str:
    return GENERAL_COURSE if course is None else course


class TurnExists(RuntimeError):
    """Another request recorded this ``(owner, request_id)`` first."""


@dataclass(frozen=True, slots=True)
class TurnRecord:
    job_id: UUID
    owner_user_id: str
    request_id: UUID
    site: str
    channel_id: str
    #: ``None``: the general conversation (no course).
    course: str | None
    lesson: str | None
    mode: str
    question_digest: str
    created_at: datetime
    #: M1: the app's conversation (canonical UUIDv4); ``None`` is the default one.
    conversation_id: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationRow:
    """One conversation of a student in one course, as the list shows it (M1, 2026-11-05)."""

    channel_id: str
    #: The app's id; ``None`` when no turn of the channel recorded one.
    conversation_id: str | None
    last_activity_at: datetime
    turn_count: int
    #: The first question asked in it (``rag_chat_jobs.question``), if its job exists.
    first_question: str | None


@dataclass(frozen=True, slots=True)
class TurnJob:
    """The parts of the turn's ``rag_chat_jobs`` row the contract needs."""

    state: str
    answer_content: str | None
    outcome: str | None
    failure_kind: str | None
    owner_user_id: str
    site: str
    channel_id: str
    question_message_id: str
    source_revision: int
    question_digest: str | None
    #: The question text the job answers (``rag_chat_jobs.question``).
    question: str | None = None


@dataclass(frozen=True, slots=True)
class TurnCitationRow:
    """One displayed citation of a delivered answer (``TurnCitationReader``'s answer)."""

    rank: int
    title: str
    course: str | None
    lesson: str | None
    #: The student's own file (its ``file_id``); ``None`` for a course source.
    file_id: str | None = None
    #: The cited version's file name: the «المصادر» line names a student's
    #: file by it (``e2e-note.txt``), while ``title`` drops the extension.
    source_name: str | None = None
    #: The LMS positions ``get_lesson`` opens (``idx`` of the chapter and lesson rows).
    chapter_number: int | None = None
    lesson_number: int | None = None


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _record(row: MobileAssistantTurn) -> TurnRecord:
    return TurnRecord(
        job_id=row.job_id, owner_user_id=row.owner_user_id, request_id=UUID(row.request_id), site=row.site,
        channel_id=row.channel_id, course=row.course or None, lesson=row.lesson, mode=row.mode,
        question_digest=row.question_digest, created_at=_aware(row.created_at),
        conversation_id=row.conversation_id,
    )


def _outcome(decision_json: str | None) -> str | None:
    if not isinstance(decision_json, str):
        return None
    try:
        decision = json.loads(decision_json)
    except ValueError:
        return None
    outcome = decision.get("outcome") if isinstance(decision, dict) else None
    return outcome if isinstance(outcome, str) else None


class MobileTurnStore:
    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory

    # -- turns ------------------------------------------------------------

    def find(self, *, owner_user_id: str, request_id: UUID) -> TurnRecord | None:
        with self._session_factory() as session:
            row = session.scalars(select(MobileAssistantTurn).where(
                MobileAssistantTurn.owner_user_id == owner_user_id,
                MobileAssistantTurn.request_id == str(request_id),
            )).one_or_none()
            # ``utf8mb4_unicode_ci`` compares with PAD SPACE (CLAUDE.md §5.6):
            # the owner must match in Python too.
            return _record(row) if row is not None and row.owner_user_id == owner_user_id else None

    def insert(self, record: TurnRecord) -> None:
        """Record a new turn; ``TurnExists`` when the ``(owner, request_id)`` is taken."""

        try:
            with self._session_factory() as session, session.begin():
                session.add(MobileAssistantTurn(
                    job_id=record.job_id, owner_user_id=record.owner_user_id, request_id=str(record.request_id),
                    site=record.site, channel_id=record.channel_id, course=_stored_course(record.course),
                    lesson=record.lesson,
                    mode=record.mode, question_digest=record.question_digest,
                    created_at=normalize_utc(record.created_at).replace(tzinfo=None),
                    conversation_id=record.conversation_id,
                ))
        except IntegrityError:
            raise TurnExists("request_id already recorded") from None

    def delete_unaccepted(self, record: TurnRecord) -> bool:
        """Remove a turn whose job was never written, so its ``request_id`` can be retried."""

        with self._session_factory() as session, session.begin():
            if session.get(RagChatJob, record.job_id) is not None:
                return False
            result = session.execute(delete(MobileAssistantTurn).where(
                MobileAssistantTurn.job_id == record.job_id,
                MobileAssistantTurn.owner_user_id == record.owner_user_id,
            ))
            return bool(result.rowcount)

    def count_since(self, *, owner_user_id: str, since: datetime) -> int:
        """The student's questions since ``since`` on every channel (R5): Raven's count too.

        The one count both channels share (``RagChatJobRepository.
        count_student_questions_since``): accepted answer jobs, course
        commands excluded.
        """

        with self._session_factory() as session:
            return RagChatJobRepository(session).count_student_questions_since(
                owner_user_id=owner_user_id, since=since)

    def page(
        self, *, owner_user_id: str, limit: int, before: TurnRecord | None = None, course: str | None = None,
        channel_id: str | None = None, general: bool = False,
    ) -> list[TurnRecord]:
        """Newest first; ``before`` is the last turn of the previous page (exclusive).

        ``course`` filters; ``general`` (2026-11-10) keeps only the general
        (course-less) turns instead; ``channel_id`` (W6) keeps one
        conversation of either.
        """

        if general and course is not None:
            raise ValueError("a page is of one course or of the general conversations, not both")
        wanted = GENERAL_COURSE if general else course
        conditions = [MobileAssistantTurn.owner_user_id == owner_user_id]
        if wanted is not None:
            conditions.append(MobileAssistantTurn.course == wanted)
        if channel_id is not None:
            conditions.append(MobileAssistantTurn.channel_id == channel_id)
        if before is not None:
            created = normalize_utc(before.created_at).replace(tzinfo=None)
            conditions.append(or_(
                MobileAssistantTurn.created_at < created,
                and_(MobileAssistantTurn.created_at == created, MobileAssistantTurn.job_id < before.job_id),
            ))
        with self._session_factory() as session:
            rows = session.scalars(
                select(MobileAssistantTurn).where(*conditions)
                .order_by(MobileAssistantTurn.created_at.desc(), MobileAssistantTurn.job_id.desc())
                .limit(limit)
            ).all()
            return [
                _record(row) for row in rows
                if row.owner_user_id == owner_user_id and (wanted is None or row.course == wanted)
                and (channel_id is None or row.channel_id == channel_id)
            ]

    def conversations(self, *, owner_user_id: str, course: str | None) -> list[ConversationRow]:
        """Every conversation of the student in one course, newest activity first (M1).

        ``course=None`` (2026-11-10): the student's general conversations.

        One read of the student's turns of the course (``ix_rag_mobile_turn_
        owner_created``) grouped by channel, then one read of the first
        question of each.  Unpaged: the service pages the result.
        """

        course = _stored_course(course)
        with self._session_factory() as session:
            rows = session.execute(
                select(MobileAssistantTurn.owner_user_id, MobileAssistantTurn.course, MobileAssistantTurn.channel_id,
                       MobileAssistantTurn.conversation_id, MobileAssistantTurn.job_id, MobileAssistantTurn.created_at)
                .where(MobileAssistantTurn.owner_user_id == owner_user_id, MobileAssistantTurn.course == course)
                .order_by(MobileAssistantTurn.created_at.asc(), MobileAssistantTurn.job_id.asc())
            ).all()
            groups: dict[str, dict[str, Any]] = {}
            for row in rows:
                # PAD SPACE collation (CLAUDE.md §5.6): the owner and course must match in Python too.
                if row.owner_user_id != owner_user_id or row.course != course:
                    continue
                group = groups.setdefault(row.channel_id, {
                    "conversation_id": None, "first_job": row.job_id, "count": 0, "last": row.created_at})
                group["count"] += 1
                group["last"] = row.created_at
                group["conversation_id"] = group["conversation_id"] or row.conversation_id
            first_jobs = [group["first_job"] for group in groups.values()]
            questions = dict(session.execute(
                select(RagChatJob.id, RagChatJob.question).where(RagChatJob.id.in_(first_jobs))
            ).all()) if first_jobs else {}
        listed = [
            ConversationRow(
                channel_id=channel, conversation_id=group["conversation_id"], last_activity_at=_aware(group["last"]),
                turn_count=group["count"], first_question=questions.get(group["first_job"]),
            )
            for channel, group in groups.items()
        ]
        listed.sort(key=lambda item: (item.last_activity_at, item.channel_id), reverse=True)
        return listed

    # -- the job -----------------------------------------------------------

    def job(self, record: TurnRecord) -> TurnJob | None:
        with self._session_factory() as session:
            row = session.get(RagChatJob, record.job_id)
            if row is None or row.owner_user_id != record.owner_user_id or row.channel_id != record.channel_id:
                return None
            return TurnJob(
                state=row.state, answer_content=row.answer_content, outcome=_outcome(row.answer_decision_json),
                failure_kind=row.failure_kind, owner_user_id=row.owner_user_id, site=row.site,
                channel_id=row.channel_id, question_message_id=row.question_message_id,
                source_revision=row.source_revision, question_digest=row.question_digest,
                question=row.question,
            )
