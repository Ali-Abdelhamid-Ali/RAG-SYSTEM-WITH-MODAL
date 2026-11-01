"""Seed the local library with LMS courses and chapters from a JSON file.

Locally there is no Frappe LMS to sync from, so ``local_backend.py seed``
feeds the same importer the LMS sync uses (``import_lms_catalog``, with the
sync's own system moderator actor) from a hand-written file.  Run it only
through ``local_backend.py``, which sets the local database environment.

File shape::

    {"courses": [{"name": "LOCAL-COURSE-ANATOMY", "title": "Anatomy",
                  "chapters": [{"name": "LOCAL-CH-ANATOMY-1", "title": "Upper limb"}]}]}

A course ``name`` is what a student lists in ``lms_courses`` of the
dev identity file; its ``course_ref`` is ``lms-course/<name>`` hashed by
``canonical_lms_course_ref``.  Importing the same file twice changes nothing.
A chapter may list ``lessons`` the same way.

``bind <resource_id> <lesson name>`` places an already indexed resource in
one seeded lesson, as an administrator's upload into that lesson would be:
in an LMS course every public source is lesson-bound (the live lesson check,
``scr/shared/lms_access.py``).  Only the SQL ``lesson_ref`` changes; the
vectors are found by version and are not re-embedded.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from sqlalchemy import select

from scr.DB.database import DatabaseSettings, create_session_factory
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.integrations.lms_contract import LmsCatalogPage, LmsNode
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.core import LibraryRepository
from scr.stores.library.lms_import import import_lms_catalog, lms_node_alias
from scr.stores.library.lms_sync import lms_sync_actor

#: A fixed timestamp keeps every digest, and so every re-import, unchanged.
SEED_MODIFIED = datetime(2026, 11, 1, tzinfo=timezone.utc)


class SeedLesson(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=140)
    title: str = Field(min_length=1, max_length=512)


class SeedChapter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=140)
    title: str = Field(min_length=1, max_length=512)
    lessons: tuple[SeedLesson, ...] = ()


class SeedCourse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=140)
    title: str = Field(min_length=1, max_length=512)
    chapters: tuple[SeedChapter, ...] = ()


class SeedFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    courses: tuple[SeedCourse, ...] = Field(min_length=1, max_length=100)


def _node(*, kind: str, name: str, parent: str | None, title: str, order: int) -> LmsNode:
    doctype = {"course": "LMS Course", "chapter": "Course Chapter", "lesson": "Course Lesson"}[kind]
    published = True if kind == "course" else None
    digest = sha256(json.dumps([doctype, name, parent, title, order, published]).encode()).hexdigest()
    return LmsNode(
        doctype=doctype, name=name, kind=kind, parent=parent, title=title, title_ar=None,
        sort_order=order, published=published, modified=SEED_MODIFIED, digest=digest,
        education_course=None, programs=(),
    )


def seed_pages(seed: SeedFile) -> tuple[LmsCatalogPage, ...]:
    items: list[LmsNode] = []
    for course_order, course in enumerate(seed.courses):
        items.append(_node(kind="course", name=course.name, parent=None, title=course.title, order=course_order))
        for chapter_order, chapter in enumerate(course.chapters):
            items.append(_node(kind="chapter", name=chapter.name, parent=course.name, title=chapter.title, order=chapter_order))
            for lesson_order, lesson in enumerate(chapter.lessons):
                items.append(_node(kind="lesson", name=lesson.name, parent=chapter.name, title=lesson.title, order=lesson_order))
    return (LmsCatalogPage(contract_version="lms-read-v1", items=tuple(items), next_cursor=None),)


def _session():
    return create_session_factory(DatabaseSettings.from_environment())()


def bind(resource_id: str, lesson_name: str) -> int:
    """Put an indexed resource in a seeded lesson of its own course and chapter."""

    alias = lms_node_alias("lesson", lesson_name)
    session = _session()
    try:
        resource = session.get(RagLibraryResource, UUID(resource_id))
        lesson = session.scalar(select(RagLibraryNode).where(RagLibraryNode.local_alias == alias))
        if resource is None or lesson is None or lesson.kind != "lesson":
            raise SystemExit("unknown resource or lesson; seed the lesson first")
        chapter = session.get(RagLibraryNode, lesson.parent_id)
        if resource.scope != "public" or lesson.course_ref != resource.course_ref or chapter is None \
                or chapter.local_alias != resource.chapter_ref:
            raise SystemExit("the lesson is not in the resource's course and chapter")
        resource.lesson_ref = alias
        session.commit()
    finally:
        session.close()
    print(f"resource {resource_id}: lesson_ref={alias}")
    return 0


def main(path: str) -> int:
    seed = SeedFile.model_validate_json(Path(path).read_text(encoding="utf-8"))
    session = _session()
    try:
        summary = import_lms_catalog(repository=LibraryRepository(session), actor=lms_sync_actor(), pages=seed_pages(seed))
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"imported: courses {summary.course}, chapters {summary.chapter}, lessons {summary.lesson}")
    for course in seed.courses:
        print(f"course {course.name}: course_ref={canonical_lms_course_ref(course.name)}")
        for chapter in course.chapters:
            print(f"  chapter {chapter.name}: chapter_ref={lms_node_alias('chapter', chapter.name)}")
            for lesson in chapter.lessons:
                print(f"    lesson {lesson.name}: lesson_ref={lms_node_alias('lesson', lesson.name)}")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["bind"]:
        raise SystemExit(bind(sys.argv[2], sys.argv[3]))
    raise SystemExit(main(sys.argv[1]))
