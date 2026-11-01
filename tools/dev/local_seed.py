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
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from scr.DB.database import DatabaseSettings, create_session_factory
from scr.integrations.lms_contract import LmsCatalogPage, LmsNode
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.core import LibraryRepository
from scr.stores.library.lms_import import import_lms_catalog, lms_node_alias
from scr.stores.library.lms_sync import lms_sync_actor

#: A fixed timestamp keeps every digest, and so every re-import, unchanged.
SEED_MODIFIED = datetime(2026, 11, 1, tzinfo=timezone.utc)


class SeedChapter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=140)
    title: str = Field(min_length=1, max_length=512)


class SeedCourse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1, max_length=140)
    title: str = Field(min_length=1, max_length=512)
    chapters: tuple[SeedChapter, ...] = ()


class SeedFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    courses: tuple[SeedCourse, ...] = Field(min_length=1, max_length=100)


def _node(*, kind: str, name: str, parent: str | None, title: str, order: int) -> LmsNode:
    doctype = {"course": "LMS Course", "chapter": "Course Chapter"}[kind]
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
    return (LmsCatalogPage(contract_version="lms-read-v1", items=tuple(items), next_cursor=None),)


def main(path: str) -> int:
    seed = SeedFile.model_validate_json(Path(path).read_text(encoding="utf-8"))
    session = create_session_factory(DatabaseSettings.from_environment())()
    try:
        summary = import_lms_catalog(repository=LibraryRepository(session), actor=lms_sync_actor(), pages=seed_pages(seed))
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"imported: courses {summary.course}, chapters {summary.chapter}")
    for course in seed.courses:
        print(f"course {course.name}: course_ref={canonical_lms_course_ref(course.name)}")
        for chapter in course.chapters:
            print(f"  chapter {chapter.name}: chapter_ref={lms_node_alias('chapter', chapter.name)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
