"""The mobile turn ledger (WS3; ``answering`` since review-fix-a).  Short transactions only.

* ``rag_mobile_assistant_turns`` (``MobileAssistantTurn``): find a turn by
  ``(owner, request_id)``, record a new one, delete one whose job was never
  accepted, count a student's recent turns (the rate limit) and page through
  them newest first.
* ``rag_chat_jobs``: the state, outcome and answer of a turn's job.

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

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from scr.DB.models.base import normalize_utc
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.DB.models.rag_chat_job import RagChatJob

__all__ = [
    "MobileTurnStore",
    "TurnCitationRow",
    "TurnExists",
    "TurnJob",
    "TurnRecord",
]


class TurnExists(RuntimeError):
    """Another request recorded this ``(owner, request_id)`` first."""


@dataclass(frozen=True, slots=True)
class TurnRecord:
    job_id: UUID
    owner_user_id: str
    request_id: UUID
    site: str
    channel_id: str
    course: str
    lesson: str | None
    mode: str
    question_digest: str
    created_at: datetime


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
        channel_id=row.channel_id, course=row.course, lesson=row.lesson, mode=row.mode,
        question_digest=row.question_digest, created_at=_aware(row.created_at),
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
                    site=record.site, channel_id=record.channel_id, course=record.course, lesson=record.lesson,
                    mode=record.mode, question_digest=record.question_digest,
                    created_at=normalize_utc(record.created_at).replace(tzinfo=None),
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
        with self._session_factory() as session:
            return int(session.scalar(select(func.count()).select_from(MobileAssistantTurn).where(
                MobileAssistantTurn.owner_user_id == owner_user_id,
                MobileAssistantTurn.created_at >= normalize_utc(since).replace(tzinfo=None),
            )) or 0)

    def page(
        self, *, owner_user_id: str, limit: int, before: TurnRecord | None = None, course: str | None = None
    ) -> list[TurnRecord]:
        """Newest first; ``before`` is the last turn of the previous page (exclusive); ``course`` filters."""

        conditions = [MobileAssistantTurn.owner_user_id == owner_user_id]
        if course is not None:
            conditions.append(MobileAssistantTurn.course == course)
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
                if row.owner_user_id == owner_user_id and (course is None or row.course == course)
            ]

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
            )
