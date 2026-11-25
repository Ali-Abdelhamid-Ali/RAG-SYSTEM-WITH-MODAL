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

from sqlalchemy import LargeBinary, and_, cast, delete, func, or_, select
from sqlalchemy.orm import aliased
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

    def _conversation_query(self, owner_user_id: str, course: str | None) -> Any:
        stored_course = _stored_course(course)
        turn = MobileAssistantTurn
        groups = (select(turn.channel_id.label("channel_id"),
                         func.max(turn.conversation_id).label("conversation_id"),
                         func.max(turn.created_at).label("last_activity_at"),
                         func.count().label("turn_count"))
                  .where(turn.owner_user_id == owner_user_id, turn.course == stored_course,
                         cast(turn.owner_user_id, LargeBinary) == owner_user_id.encode("utf-8"),
                         cast(turn.course, LargeBinary) == stored_course.encode("utf-8"))
                  .group_by(turn.channel_id).subquery())
        first = aliased(MobileAssistantTurn)
        first_job = (select(first.job_id).where(
            first.owner_user_id == owner_user_id, first.course == stored_course,
            cast(first.owner_user_id, LargeBinary) == owner_user_id.encode("utf-8"),
            cast(first.course, LargeBinary) == stored_course.encode("utf-8"),
            first.channel_id == groups.c.channel_id,
        ).order_by(first.created_at.asc(), first.job_id.asc()).limit(1).correlate(groups).scalar_subquery())
        return select(groups, RagChatJob.question.label("first_question")).outerjoin(
            RagChatJob, RagChatJob.id == first_job)

    @staticmethod
    def _conversation_row(row: Any) -> ConversationRow:
        return ConversationRow(channel_id=row.channel_id, conversation_id=row.conversation_id,
                               last_activity_at=_aware(row.last_activity_at), turn_count=row.turn_count,
                               first_question=row.first_question)

    def conversation_anchor(self, *, owner_user_id: str, course: str | None, channel_id: str) -> ConversationRow | None:
        query = self._conversation_query(owner_user_id, course)
        groups = query.get_final_froms()[0].left
        with self._session_factory() as session:
            row = session.execute(query.where(groups.c.channel_id == channel_id)).first()
            return self._conversation_row(row) if row is not None and row.channel_id == channel_id else None

    def conversation_page(
        self, *, owner_user_id: str, course: str | None, limit: int, before: ConversationRow | None = None,
    ) -> list[ConversationRow]:
        query = self._conversation_query(owner_user_id, course)
        groups = query.get_final_froms()[0].left
        if before is not None:
            at = normalize_utc(before.last_activity_at).replace(tzinfo=None)
            query = query.where(or_(groups.c.last_activity_at < at,
                                    and_(groups.c.last_activity_at == at, groups.c.channel_id < before.channel_id)))
        query = query.order_by(groups.c.last_activity_at.desc(), groups.c.channel_id.desc()).limit(limit)
        with self._session_factory() as session:
            return [self._conversation_row(row) for row in session.execute(query).all()]

    def conversations(self, *, owner_user_id: str, course: str | None) -> list[ConversationRow]:
        """Compatibility read for callers that need all conversations."""
        query = self._conversation_query(owner_user_id, course)
        groups = query.get_final_froms()[0].left
        with self._session_factory() as session:
            rows = session.execute(query.order_by(groups.c.last_activity_at.desc(), groups.c.channel_id.desc())).all()
            return [self._conversation_row(row) for row in rows]

    # -- the job -----------------------------------------------------------

    def jobs_for_turns(self, records: list[TurnRecord]) -> dict[UUID, TurnJob]:
        if not records:
            return {}
        by_id = {record.job_id: record for record in records}
        with self._session_factory() as session:
            rows = session.scalars(select(RagChatJob).where(RagChatJob.id.in_(by_id))).all()
            return {row.id: _turn_job(row) for row in rows
                    if row.owner_user_id == by_id[row.id].owner_user_id
                    and row.channel_id == by_id[row.id].channel_id and row.site == by_id[row.id].site}

    def job(self, record: TurnRecord) -> TurnJob | None:
        return self.jobs_for_turns([record]).get(record.job_id)


def _turn_job(row: RagChatJob) -> TurnJob:
    return TurnJob(
        state=row.state, answer_content=row.answer_content, outcome=_outcome(row.answer_decision_json),
        failure_kind=row.failure_kind, owner_user_id=row.owner_user_id, site=row.site,
        channel_id=row.channel_id, question_message_id=row.question_message_id,
        source_revision=row.source_revision, question_digest=row.question_digest, question=row.question,
    )
