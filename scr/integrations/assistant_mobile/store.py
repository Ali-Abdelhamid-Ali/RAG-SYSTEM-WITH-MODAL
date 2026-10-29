"""Database reads and writes of the mobile API (WS3).  Short transactions only.

* ``rag_mobile_assistant_turns`` (``MobileAssistantTurn``): find a turn by
  ``(owner, request_id)``, record a new one, delete one whose job was never
  accepted, count a student's recent turns (the rate limit) and page through
  them newest first.
* ``rag_chat_jobs``: the state, outcome and answer of a turn's job.
* ``retrieval_results`` + the library tables: the turn's *displayed*
  citations -- exactly the rows the Raven read path shows (``cited`` and
  still published), projected onto the contract's fields.  The LMS course
  and lesson are the Frappe names of the library nodes the resource sits
  under (``source_system="lms"``); a resource with no LMS node has none.

A composition-root module: it reads tables of several slices, like
``raven_job_trace_loader.py``.  Every method opens and closes its own
session; none holds a transaction across I/O.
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
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.DB.models.retrieval_result import RetrievalResult
from scr.stores.library.contracts import LMS_SOURCE_SYSTEM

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
    rank: int
    title: str
    course: str | None
    lesson: str | None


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

    def page(self, *, owner_user_id: str, limit: int, before: TurnRecord | None = None) -> list[TurnRecord]:
        """Newest first; ``before`` is the last turn of the previous page (exclusive)."""

        conditions = [MobileAssistantTurn.owner_user_id == owner_user_id]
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
            return [_record(row) for row in rows if row.owner_user_id == owner_user_id]

    # -- the job and its citations ---------------------------------------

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

    def citations(self, job: TurnJob) -> list[TurnCitationRow]:
        """The cited, still-published sources of one delivered answer, in label order."""

        with self._session_factory() as session:
            rows = session.execute(
                select(RetrievalResult.selected_rank, RagLibraryResource.title, RagLibraryResource.course_ref,
                       RagLibraryResource.lesson_ref)
                .join(RagLibraryResource, RagLibraryResource.id == RetrievalResult.rag_library_resource_id)
                .where(
                    RetrievalResult.chat_id.is_(None),
                    RetrievalResult.raven_owner_user_id == job.owner_user_id,
                    RetrievalResult.raven_site == job.site,
                    RetrievalResult.raven_channel_id == job.channel_id,
                    RetrievalResult.raven_query_message_id == job.question_message_id,
                    RetrievalResult.raven_source_revision == job.source_revision,
                    RetrievalResult.cited.is_(True),
                    RagLibraryResource.scope == "public",
                    RagLibraryResource.publication_state == "published",
                )
                .order_by(RetrievalResult.selected_rank.asc())
            ).all()
            course_refs = {row.course_ref for row in rows}
            lesson_refs = {row.lesson_ref for row in rows if row.lesson_ref is not None}
            courses = dict(session.execute(select(RagLibraryNode.course_ref, RagLibraryNode.source_id).where(
                RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "course",
                RagLibraryNode.course_ref.in_(course_refs),
            )).all()) if course_refs else {}
            lessons = dict(session.execute(select(RagLibraryNode.local_alias, RagLibraryNode.source_id).where(
                RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "lesson",
                RagLibraryNode.local_alias.in_(lesson_refs),
            )).all()) if lesson_refs else {}
        return [
            TurnCitationRow(
                rank=row.selected_rank, title=row.title, course=courses.get(row.course_ref),
                lesson=lessons.get(row.lesson_ref) if row.lesson_ref is not None else None,
            )
            for row in rows
        ]
