"""The course menu a student picks from, on the real MariaDB head (M13, T15).

``LibraryManagementService.list_selectable_courses`` offers a course only when
it is in the actor's grants *and* holds at least one published public resource
in a chapter whose active version was index-verified for exactly its text.
Course nodes group by their LMS course key (decision ق-W), so one LMS course
listed by two programmes is one line.  ``plan_whole_course_selection`` expands
chosen keys to every chapter *with retrievable content* of every course behind
them; an empty chapter is neither counted nor selected (review fix), and a
course too large to be chosen even alone is not offered.
"""
from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource, RagLibraryVersion
from scr.DB.schemas.native_library import NativeLibraryCourseSelection
from scr.stores.library.contracts import LibraryActor, canonical_course_ref, canonical_lms_course_ref
from scr.stores.library.management import (
    WHOLE_COURSE_MAX_CHAPTERS,
    LibraryManagementService,
    SelectableCourse,
)

pytestmark = pytest.mark.non_rag_mariadb

ANATOMY = canonical_lms_course_ref("LMS-ANATOMY")
PHYSIOLOGY = canonical_lms_course_ref("LMS-PHYSIOLOGY")
PROGRAMME_ANATOMY = canonical_course_ref("Medicine", 1, "S1", "ANAT-101")
DENTAL_ANATOMY = canonical_course_ref("Dentistry", 1, "S1", "ANAT-101")
PHARMACOLOGY = canonical_course_ref("Medicine", 2, "S1", "PHAR-201")
EMPTY = canonical_course_ref("Medicine", 2, "S1", "EMPTY-202")


@pytest.fixture
def factory(migrated_native_schema):
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('moderator')"))
    return factory


def _course(session, ref: str, title: str, *, lms: str | None = None, display: str | None = None) -> None:
    session.add(RagLibraryNode(
        source_system="lms" if ref.startswith("lms-course/") else "catalog", source_id=uuid4().hex,
        local_alias=f"course:{uuid4().hex}", kind="course", title=title, display_title=display,
        course_ref=ref, lms_course_ref=lms,
    ))


def _chapter(session, ref: str, alias: str) -> None:
    session.add(RagLibraryNode(
        source_system="lms", source_id=uuid4().hex, source_context=ref, local_alias=alias,
        kind="chapter", title=alias, course_ref=ref,
    ))


def _resource(session, ref: str, chapter: str | None, *, scope: str = "public", published: bool = True,
              state: str = "active", verified: bool = True, digest_matches: bool = True) -> None:
    digest = sha256(uuid4().bytes).hexdigest()
    resource = RagLibraryResource(
        scope=scope, owner_user_id="moderator" if scope == "private" else None, course_ref=ref,
        chapter_ref=chapter, title="Lecture", created_by_user_id="moderator",
        publication_state="published" if published else "draft",
    )
    session.add(resource)
    session.flush()
    version = RagLibraryVersion(
        resource_id=resource.id, version_number=1, state=state, text_digest=digest,
        indexed_text_digest=digest if digest_matches else "0" * 64,
        index_verified_at=datetime.now(UTC).replace(tzinfo=None) if verified else None,
        original_retention="academic_ephemeral", created_by_user_id="moderator",
    )
    session.add(version)
    session.flush()
    resource.active_version_id = version.id


def _seed(factory) -> None:
    with factory.begin() as session:
        # One LMS course listed by two programmes, plus its own LMS node.
        _course(session, ANATOMY, "Anatomy (LMS)", lms=ANATOMY, display="علم التشريح")
        _course(session, PROGRAMME_ANATOMY, "Anatomy", lms=ANATOMY)
        _course(session, DENTAL_ANATOMY, "Dental anatomy", lms=ANATOMY)
        _course(session, PHYSIOLOGY, "Physiology", lms=PHYSIOLOGY)
        _course(session, PHARMACOLOGY, "Pharmacology")
        _course(session, EMPTY, "Empty course")
        for alias in ("chapter:anat-1", "chapter:anat-2"):
            _chapter(session, ANATOMY, alias)
        _chapter(session, PROGRAMME_ANATOMY, "chapter:programme-notes")
        _chapter(session, PHYSIOLOGY, "chapter:phys-1")
        _chapter(session, PHARMACOLOGY, "chapter:phar-1")
        _chapter(session, EMPTY, "chapter:empty-1")
        _resource(session, ANATOMY, "chapter:anat-1")
        _resource(session, PROGRAMME_ANATOMY, "chapter:programme-notes")
        _resource(session, PHYSIOLOGY, "chapter:phys-1")
        _resource(session, PHARMACOLOGY, "chapter:phar-1")
        # Nothing below makes EMPTY selectable.
        _resource(session, EMPTY, "chapter:empty-1", published=False)
        _resource(session, EMPTY, "chapter:empty-1", verified=False)
        _resource(session, EMPTY, "chapter:empty-1", digest_matches=False)
        _resource(session, EMPTY, "chapter:empty-1", state="superseded")
        _resource(session, EMPTY, None)
        _resource(session, EMPTY, "chapter:empty-1", scope="private")


def test_only_enrolled_courses_with_verified_published_content_are_offered(factory) -> None:
    _seed(factory)
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({ANATOMY, PROGRAMME_ANATOMY, PHARMACOLOGY, EMPTY}))
    offered = service.list_selectable_courses(actor=student)
    assert offered == (
        SelectableCourse(ref=PHARMACOLOGY, title="Pharmacology", course_refs=(PHARMACOLOGY,), chapter_count=1),
        # The LMS course's own node names the line; both refs are behind it.
        SelectableCourse(
            # ``chapter:anat-2`` holds nothing, so it is not counted.
            ref=ANATOMY, title="علم التشريح", course_refs=tuple(sorted((ANATOMY, PROGRAMME_ANATOMY))), chapter_count=2,
        ),
    )
    # Not enrolled in physiology (it has content), nor in the dental listing.
    assert PHYSIOLOGY not in {course.ref for course in offered}
    assert service.list_selectable_courses(actor=LibraryActor("outsider", frozenset(), frozenset())) == ()


def test_a_programme_course_without_its_lms_grant_is_offered_under_the_lms_key(factory) -> None:
    _seed(factory)
    offered = LibraryManagementService(factory).list_selectable_courses(
        actor=LibraryActor("student", frozenset(), frozenset({PROGRAMME_ANATOMY})),
    )
    assert offered == (SelectableCourse(ANATOMY, "Anatomy", (PROGRAMME_ANATOMY,), 1),)


def test_a_plan_expands_every_chapter_and_reports_withdrawn_keys(factory) -> None:
    _seed(factory)
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({ANATOMY, PROGRAMME_ANATOMY, PHARMACOLOGY}))
    plan = service.plan_whole_course_selection(actor=student, course_keys=(ANATOMY, PHYSIOLOGY))
    assert [course.ref for course in plan.kept] == [ANATOMY]
    assert plan.dropped_refs == (PHYSIOLOGY,) and plan.over_limit is False
    assert set(plan.course_selections) == {
        # The empty ``chapter:anat-2`` is not selected.
        NativeLibraryCourseSelection.from_values(course_ref=ANATOMY, chapter_refs=["chapter:anat-1"]),
        NativeLibraryCourseSelection.from_values(course_ref=PROGRAMME_ANATOMY, chapter_refs=["chapter:programme-notes"]),
    }
    # The plan is authorized by the same validator a bridge selection passes.
    selection = service.validate_native_raven_multi_selection(actor=student, course_selections=plan.course_selections)
    assert {entry.course_ref for entry in selection.course_entries} == {ANATOMY, PROGRAMME_ANATOMY}


def test_a_large_course_with_few_content_chapters_is_selectable(factory) -> None:
    """60 chapters, 3 with content: offered, and a plan selects exactly those 3."""

    _seed(factory)
    with factory.begin() as session:
        for index in range(60):
            _chapter(session, PHARMACOLOGY, f"chapter:phar-extra-{index:02d}")
        for index in (5, 17, 42):
            _resource(session, PHARMACOLOGY, f"chapter:phar-extra-{index:02d}")
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({PHARMACOLOGY}))
    assert service.list_selectable_courses(actor=student) == (
        SelectableCourse(PHARMACOLOGY, "Pharmacology", (PHARMACOLOGY,), 4),
    )
    plan = service.plan_whole_course_selection(actor=student, course_keys=(PHARMACOLOGY,))
    assert plan.over_limit is False and plan.dropped_refs == ()
    assert plan.course_selections == (NativeLibraryCourseSelection.from_values(
        course_ref=PHARMACOLOGY,
        chapter_refs=["chapter:phar-1", "chapter:phar-extra-05", "chapter:phar-extra-17", "chapter:phar-extra-42"],
    ),)
    selection = service.validate_native_raven_multi_selection(actor=student, course_selections=plan.course_selections)
    assert {entry.course_ref for entry in selection.course_entries} == {PHARMACOLOGY}


def test_a_course_too_large_to_choose_alone_is_not_offered(factory) -> None:
    """Listing a course that ``/مادة N`` must always refuse would be a dead end."""

    _seed(factory)
    with factory.begin() as session:
        for index in range(WHOLE_COURSE_MAX_CHAPTERS):
            alias = f"chapter:phar-extra-{index:02d}"
            _chapter(session, PHARMACOLOGY, alias)
            _resource(session, PHARMACOLOGY, alias)
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({PHARMACOLOGY, PHYSIOLOGY}))
    # 51 content chapters: never selectable, so never listed.
    assert [course.ref for course in service.list_selectable_courses(actor=student)] == [PHYSIOLOGY]
    plan = service.plan_whole_course_selection(actor=student, course_keys=(PHARMACOLOGY,))
    assert plan.dropped_refs == (PHARMACOLOGY,) and plan.course_selections == ()


def test_a_plan_over_the_chapter_bound_builds_nothing(factory) -> None:
    """Two courses selectable alone can still outgrow one selection together."""

    _seed(factory)
    half = WHOLE_COURSE_MAX_CHAPTERS // 2
    with factory.begin() as session:
        for ref, prefix in ((PHARMACOLOGY, "phar"), (PHYSIOLOGY, "phys")):
            for index in range(half):
                alias = f"chapter:{prefix}-extra-{index:02d}"
                _chapter(session, ref, alias)
                _resource(session, ref, alias)
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({PHARMACOLOGY, PHYSIOLOGY}))
    assert {course.ref for course in service.list_selectable_courses(actor=student)} == {PHARMACOLOGY, PHYSIOLOGY}
    plan = service.plan_whole_course_selection(actor=student, course_keys=(PHARMACOLOGY, PHYSIOLOGY))
    assert plan.over_limit is True and plan.course_selections == ()
    assert {course.ref for course in plan.kept} == {PHARMACOLOGY, PHYSIOLOGY}
