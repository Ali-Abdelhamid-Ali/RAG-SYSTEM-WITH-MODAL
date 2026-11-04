"""The mobile turn's displayed citations (WS3; split out of ``store.py`` in review-fix-a).

``MobileTurnCitationReader`` implements the service's ``TurnCitationReader``
port: the cited, still-published sources of one delivered answer, in label
order -- exactly the rows the Raven read path shows -- projected onto the
contract's fields.  The LMS course and lesson are the Frappe names of the
library nodes the resource sits under (``source_system="lms"``); a resource
with no LMS node has none.

A composition-root module: it joins ``retrieval_results`` (``retrieval``)
with the library tables (``library``) for a job ``answering`` owns, the same
shape as ``raven_job_trace_loader.py``.  One short read-only session.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import and_, or_, select

from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource, RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.integrations.assistant_mobile.store import TurnCitationRow, TurnJob
from scr.stores.library.contracts import LMS_SOURCE_SYSTEM

__all__ = ["MobileTurnCitationReader"]


class MobileTurnCitationReader:
    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory

    def citations(self, job: TurnJob) -> list[TurnCitationRow]:
        """The cited sources of one delivered answer, in label order.

        A public source shows while it is still published; a private file
        shows only to its owner (the asker) while it is not withdrawn, under
        its own title and the turn's course (it has no LMS lesson).
        """

        with self._session_factory() as session:
            rows = session.execute(
                select(RetrievalResult.selected_rank, RagLibraryResource.id, RagLibraryResource.scope,
                       RagLibraryResource.title, RagLibraryResource.course_ref, RagLibraryResource.lesson_ref,
                       RagLibraryVersion.source_name)
                .join(RagLibraryResource, RagLibraryResource.id == RetrievalResult.rag_library_resource_id)
                .outerjoin(RagLibraryVersion, RagLibraryVersion.id == RetrievalResult.rag_library_version_id)
                .where(
                    RetrievalResult.chat_id.is_(None),
                    RetrievalResult.raven_owner_user_id == job.owner_user_id,
                    RetrievalResult.raven_site == job.site,
                    RetrievalResult.raven_channel_id == job.channel_id,
                    RetrievalResult.raven_query_message_id == job.question_message_id,
                    RetrievalResult.raven_source_revision == job.source_revision,
                    RetrievalResult.cited.is_(True),
                    or_(
                        and_(RagLibraryResource.scope == "public",
                             RagLibraryResource.publication_state == "published"),
                        # The asker's own file, still theirs and not withdrawn;
                        # another user's private file is never displayed.
                        and_(RagLibraryResource.scope == "private",
                             RagLibraryResource.owner_user_id == job.owner_user_id,
                             RagLibraryResource.publication_state == "private"),
                    ),
                )
                .order_by(RetrievalResult.selected_rank.asc())
            ).all()
            course_refs = {row.course_ref for row in rows}
            lesson_refs = {row.lesson_ref for row in rows if row.lesson_ref is not None}
            courses = dict(session.execute(select(RagLibraryNode.course_ref, RagLibraryNode.source_id).where(
                RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "course",
                RagLibraryNode.course_ref.in_(course_refs),
            )).all()) if course_refs else {}
            lessons = {
                lesson.local_alias: lesson
                for lesson in session.execute(select(
                    RagLibraryNode.local_alias, RagLibraryNode.source_id, RagLibraryNode.sort_order,
                    RagLibraryNode.parent_id,
                ).where(
                    RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "lesson",
                    RagLibraryNode.local_alias.in_(lesson_refs),
                )).all()
            } if lesson_refs else {}
            chapter_ids = {lesson.parent_id for lesson in lessons.values() if lesson.parent_id is not None}
            chapters = dict(session.execute(select(RagLibraryNode.id, RagLibraryNode.sort_order).where(
                RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "chapter",
                RagLibraryNode.id.in_(chapter_ids),
            )).all()) if chapter_ids else {}
        return [_citation_row(row, courses=courses, lessons=lessons, chapters=chapters) for row in rows]


def _citation_row(row: Any, *, courses: dict, lessons: dict, chapters: dict) -> TurnCitationRow:
    """One cited source: a student's own file carries its ``file_id``; an LMS
    lesson carries the names and positions the app opens it by."""

    if row.scope == "private":
        return TurnCitationRow(
            rank=row.selected_rank, title=row.title, course=courses.get(row.course_ref), lesson=None,
            file_id=str(row.id), source_name=getattr(row, "source_name", None),
        )
    lesson = lessons.get(row.lesson_ref) if row.lesson_ref is not None else None
    return TurnCitationRow(
        rank=row.selected_rank, title=row.title, course=courses.get(row.course_ref),
        lesson=lesson.source_id if lesson is not None else None,
        chapter_number=chapters.get(lesson.parent_id) if lesson is not None else None,
        lesson_number=lesson.sort_order if lesson is not None else None,
    )
