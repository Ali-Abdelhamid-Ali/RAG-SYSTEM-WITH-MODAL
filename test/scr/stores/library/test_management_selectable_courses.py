"""The course menu a student picks from, on the real MariaDB head (M13, T15).

``LibraryManagementService.list_selectable_courses`` offers a course only when
it is in the actor's grants *and* holds at least one published public resource
in a chapter whose active version was index-verified for exactly its text.
Course nodes group by their LMS course key (decision ق-W), so one LMS course
listed by two programmes is one line.  ``plan_whole_course_selection`` expands
chosen keys to every chapter *with retrievable content* of every course behind
them; an empty chapter is neither counted nor selected (review fix), and a
course too large to be chosen even alone is not offered.  A student's own
ready private files in a course also make it selectable -- for that student
only -- and a whole-course plan names them (2026-11-01).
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



# ---------------------------------------------------------------------------
# M13 T20: books chosen by id
# ---------------------------------------------------------------------------


def _book(session, ref: str, chapter: str | None, title: str, *, published: bool = True, active: bool = True):
    digest = sha256(uuid4().bytes).hexdigest()
    resource = RagLibraryResource(
        scope="public", owner_user_id=None, course_ref=ref, chapter_ref=chapter, title=title,
        created_by_user_id="moderator", publication_state="published" if published else "draft",
    )
    session.add(resource)
    session.flush()
    version = RagLibraryVersion(
        resource_id=resource.id, version_number=1, state="active", text_digest=digest, indexed_text_digest=digest,
        index_verified_at=datetime.now(UTC).replace(tzinfo=None), original_retention="academic_ephemeral",
        created_by_user_id="moderator",
    )
    session.add(version)
    session.flush()
    if active:
        resource.active_version_id = version.id
    return resource.id


def _books(factory) -> dict[str, object]:
    _seed(factory)
    with factory.begin() as session:
        return {
            "atlas": _book(session, ANATOMY, "chapter:anat-1", "Netter Atlas"),
            "gray": _book(session, PROGRAMME_ANATOMY, "chapter:programme-notes", "Gray's Anatomy"),
            "katzung": _book(session, PHARMACOLOGY, "chapter:phar-1", "Katzung"),
            "guyton": _book(session, PHYSIOLOGY, "chapter:phys-1", "Guyton"),
            "draft": _book(session, PHARMACOLOGY, "chapter:phar-1", "Draft book", published=False),
            "inactive": _book(session, PHARMACOLOGY, "chapter:phar-1", "Inactive book", active=False),
        }


STUDENT = LibraryActor("student", frozenset(), frozenset({ANATOMY, PROGRAMME_ANATOMY, PHARMACOLOGY}))


def test_the_book_menu_lists_retrievable_books_of_offered_course_keys_only(factory) -> None:
    from scr.stores.library.management import SelectableBook

    books = _books(factory)
    service = LibraryManagementService(factory)
    listed = service.list_selectable_books(actor=STUDENT, course_keys=(PHARMACOLOGY, ANATOMY, PHYSIOLOGY))
    titles = [book.title for book in listed]
    # Course title order (Pharmacology, then علم التشريح), then book title; the
    # unpublished and inactive books, the seed's "Lecture" rows aside, are absent.
    assert "Draft book" not in titles and "Inactive book" not in titles and "Guyton" not in titles
    katzung = next(book for book in listed if book.ref == str(books["katzung"]))
    assert katzung == SelectableBook(str(books["katzung"]), "Katzung", PHARMACOLOGY, PHARMACOLOGY, "Pharmacology")
    gray = next(book for book in listed if book.ref == str(books["gray"]))
    # A programme course listed under its LMS key carries that key.
    assert (gray.course_key, gray.course_ref, gray.course_title) == (ANATOMY, PROGRAMME_ANATOMY, "علم التشريح")
    assert [book.course_key for book in listed] == sorted(
        (book.course_key for book in listed), key=lambda key: 0 if key == PHARMACOLOGY else 1,
    )
    # Only the keys asked for.
    only = service.list_selectable_books(actor=STUDENT, course_keys=(PHARMACOLOGY,))
    assert {book.course_ref for book in only} == {PHARMACOLOGY}
    # Not enrolled: nothing, whatever key is asked for.
    outsider = LibraryActor("outsider", frozenset(), frozenset())
    assert service.list_selectable_books(actor=outsider, course_keys=(PHARMACOLOGY,)) == ()


def test_a_book_plan_groups_by_course_and_drops_books_the_student_may_not_read(factory) -> None:
    books = _books(factory)
    service = LibraryManagementService(factory)
    wanted = (str(books["katzung"]), str(books["atlas"]), str(books["gray"]), str(books["guyton"]),
              str(books["draft"]), "not-a-uuid")
    plan = service.plan_book_selection(actor=STUDENT, book_refs=wanted)
    assert [book.ref for book in plan.kept] == [str(books["katzung"]), str(books["atlas"]), str(books["gray"])]
    # Physiology is not an enrolled course; the draft is unpublished.
    assert plan.dropped_refs == (str(books["guyton"]), str(books["draft"]), "not-a-uuid")
    assert plan.over_limit is False
    assert set(plan.course_selections) == {
        NativeLibraryCourseSelection.from_values(course_ref=PHARMACOLOGY, public_resource_ids=[books["katzung"]]),
        NativeLibraryCourseSelection.from_values(course_ref=ANATOMY, public_resource_ids=[books["atlas"]]),
        NativeLibraryCourseSelection.from_values(course_ref=PROGRAMME_ANATOMY, public_resource_ids=[books["gray"]]),
    }
    selection = service.validate_native_raven_multi_selection(actor=STUDENT, course_selections=plan.course_selections)
    assert set(selection.public_resource_ids) == {str(books[key]) for key in ("katzung", "atlas", "gray")}


def test_a_book_of_a_course_the_student_is_not_enrolled_in_is_refused(factory) -> None:
    from scr.stores.library.contracts import LibraryAccessDenied

    books = _books(factory)
    service = LibraryManagementService(factory)
    # Physiology: published and indexed, but not one of the student's courses.
    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_selection(
            actor=STUDENT, course_ref=PHYSIOLOGY, chapter_refs=(), private_resource_ids=(),
            public_resource_ids=(books["guyton"],),
        )
    # An enrolled course cannot smuggle another course's book.
    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_selection(
            actor=STUDENT, course_ref=PHARMACOLOGY, chapter_refs=(), private_resource_ids=(),
            public_resource_ids=(books["guyton"],),
        )
    for refused in ("draft", "inactive"):
        with pytest.raises(LibraryAccessDenied):
            service.validate_native_raven_selection(
                actor=STUDENT, course_ref=PHARMACOLOGY, chapter_refs=(), private_resource_ids=(),
                public_resource_ids=(books[refused],),
            )
    accepted = service.validate_native_raven_selection(
        actor=STUDENT, course_ref=PHARMACOLOGY, chapter_refs=(), private_resource_ids=(),
        public_resource_ids=(books["katzung"],),
    )
    assert accepted.course_entries == (
        NativeLibraryCourseSelection.from_values(course_ref=PHARMACOLOGY, public_resource_ids=[books["katzung"]]),
    )


def test_search_candidates_are_exactly_the_chosen_books(factory) -> None:
    from scr.stores.library.contracts import LibraryAccessDenied, LibraryConflict

    books = _books(factory)
    service = LibraryManagementService(factory)
    # ``chapter:phar-1`` also holds the seed's "Lecture"; only the book is searched.
    candidates = service.acquire_search_candidates(
        actor=STUDENT, course_ref=PHARMACOLOGY, holder="t20", chapter_refs=frozenset(),
        private_resource_ids=frozenset(), public_resource_ids=frozenset({books["katzung"]}),
    )
    assert [(candidate.resource_id, candidate.scope) for candidate in candidates] == [(books["katzung"], "public")]
    for candidate in candidates:
        service.release_search_candidate(lease_id=candidate.lease.id, holder="t20")
    # The whole chapter, by contrast, holds both.
    chapter = service.acquire_search_candidates(
        actor=STUDENT, course_ref=PHARMACOLOGY, holder="t20-chapter", chapter_refs=frozenset({"chapter:phar-1"}),
        private_resource_ids=frozenset(),
    )
    assert books["katzung"] in {candidate.resource_id for candidate in chapter} and len(chapter) == 2
    for refused in (books["draft"], books["guyton"], uuid4()):
        with pytest.raises(LibraryAccessDenied):
            service.acquire_search_candidates(
                actor=STUDENT, course_ref=PHARMACOLOGY, holder="t20", chapter_refs=frozenset(),
                private_resource_ids=frozenset(), public_resource_ids=frozenset({refused}),
            )
    # A chosen book that lost its active version refuses instead of vanishing.
    with pytest.raises(LibraryConflict):
        service.acquire_search_candidates(
            actor=STUDENT, course_ref=PHARMACOLOGY, holder="t20", chapter_refs=frozenset(),
            private_resource_ids=frozenset(), public_resource_ids=frozenset({books["inactive"]}),
        )


def test_menu_titles_name_a_chosen_key_whether_or_not_it_is_offered(factory) -> None:
    """M13 F5 (T17 §9-ز): a button-chosen course that left the menu is still named."""

    from scr.stores.library.contracts import LibraryConflict

    _seed(factory)
    service = LibraryManagementService(factory)
    unknown = canonical_lms_course_ref("LMS-GONE")
    # The LMS key's own node (with its display title) names the line; a
    # programme course with no LMS key is named by itself; no grant is asked
    # for, so a course the student left is still named.
    assert service.course_menu_titles(course_keys=(ANATOMY, PHARMACOLOGY, unknown, ANATOMY)) == {
        ANATOMY: "علم التشريح", PHARMACOLOGY: "Pharmacology",
    }
    # A key with only programme nodes is named by the first of them.
    lone = canonical_lms_course_ref("LMS-LONE")
    medicine, dentistry = (canonical_course_ref(name, 3, "S1", "LONE-301") for name in ("Medicine", "Dentistry"))
    with factory.begin() as session:
        _course(session, medicine, "Lone (Medicine)", lms=lone)
        _course(session, dentistry, "Lone (Dentistry)", lms=lone)
    first = "Lone (Medicine)" if medicine < dentistry else "Lone (Dentistry)"
    assert service.course_menu_titles(course_keys=(lone,)) == {lone: first}
    assert service.course_menu_titles(course_keys=()) == {}
    for bad in ((ANATOMY,) * 9, [ANATOMY], ("",), (None,)):
        with pytest.raises(LibraryConflict):
            service.course_menu_titles(course_keys=bad)


# ---------------------------------------------------------------------------
# A student's own private files in a whole-course question (2026-11-01)
# ---------------------------------------------------------------------------

OPHTHALMOLOGY = canonical_lms_course_ref("LMS-OPHTHALMOLOGY")


def _own_file(session, ref: str, owner: str, *, title: str = "My notes", created_at: datetime | None = None,
              state: str = "private", verified: bool = True, version_state: str = "active"):
    digest = sha256(uuid4().bytes).hexdigest()
    resource = RagLibraryResource(
        scope="private", owner_user_id=owner, course_ref=ref, chapter_ref=None, title=title,
        created_by_user_id=owner, publication_state=state,
        **({"created_at": created_at} if created_at is not None else {}),
    )
    session.add(resource)
    session.flush()
    version = RagLibraryVersion(
        resource_id=resource.id, version_number=1, state=version_state, text_digest=digest,
        indexed_text_digest=digest, index_verified_at=datetime.now(UTC).replace(tzinfo=None) if verified else None,
        original_retention="private", created_by_user_id=owner,
    )
    session.add(version)
    session.flush()
    resource.active_version_id = version.id
    return resource.id


def _users(factory, *names: str) -> None:
    with factory.begin() as session:
        for name in names:
            session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES (:name)"), {"name": name})


def test_a_whole_course_plan_includes_only_the_askers_own_ready_files(factory) -> None:
    from scr.stores.library.contracts import LibraryAccessDenied

    _seed(factory)
    _users(factory, "owner@example.com", "other@example.com")
    with factory.begin() as session:
        mine = _own_file(session, PHARMACOLOGY, "owner@example.com", title="WHO report")
        theirs = _own_file(session, PHARMACOLOGY, "other@example.com", title="Their notes")
        # Not ready, withdrawn, or not indexed: never selected.
        _own_file(session, PHARMACOLOGY, "owner@example.com", verified=False)
        _own_file(session, PHARMACOLOGY, "owner@example.com", state="deletion_pending")
        _own_file(session, PHARMACOLOGY, "owner@example.com", version_state="superseded")
    service = LibraryManagementService(factory)
    owner = LibraryActor("owner@example.com", frozenset(), frozenset({PHARMACOLOGY}))
    other = LibraryActor("other@example.com", frozenset(), frozenset({PHARMACOLOGY}))

    plan = service.plan_whole_course_selection(actor=owner, course_keys=(PHARMACOLOGY,))
    assert plan.course_selections == (NativeLibraryCourseSelection.from_values(
        course_ref=PHARMACOLOGY, chapter_refs=["chapter:phar-1"], private_resource_ids=[mine],
    ),)
    # The same validator a bridge selection passes authorizes it.
    selection = service.validate_native_raven_multi_selection(actor=owner, course_selections=plan.course_selections)
    assert selection.course_entries[0].private_resource_ids == (str(mine),)
    # The search covers the library chapter and the owner's own file only.
    candidates = service.acquire_search_candidates(
        actor=owner, course_ref=PHARMACOLOGY, holder="own-files", chapter_refs=frozenset({"chapter:phar-1"}),
        private_resource_ids=frozenset({mine}),
    )
    found = {(candidate.resource_id, candidate.scope) for candidate in candidates}
    assert (mine, "private") in found and theirs not in {resource_id for resource_id, _ in found}
    for candidate in candidates:
        service.release_search_candidate(lease_id=candidate.lease.id, holder="own-files")

    # The other student's plan names only their own file, never the owner's.
    other_plan = service.plan_whole_course_selection(actor=other, course_keys=(PHARMACOLOGY,))
    assert other_plan.course_selections[0].private_resource_ids == (str(theirs),)
    # And a forged selection naming the owner's file is refused for them.
    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_multi_selection(actor=other, course_selections=plan.course_selections)
    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(
            actor=other, course_ref=PHARMACOLOGY, holder="forged", chapter_refs=frozenset(),
            private_resource_ids=frozenset({mine}),
        )


def test_a_course_with_only_the_owners_file_is_selectable_for_the_owner_alone(factory) -> None:
    _seed(factory)
    _users(factory, "owner@example.com", "other@example.com")
    with factory.begin() as session:
        _course(session, OPHTHALMOLOGY, "Ophthalmology", lms=OPHTHALMOLOGY)
        mine = _own_file(session, OPHTHALMOLOGY, "owner@example.com", title="WHO report")
    service = LibraryManagementService(factory)
    owner = LibraryActor("owner@example.com", frozenset(), frozenset({OPHTHALMOLOGY}))
    other = LibraryActor("other@example.com", frozenset(), frozenset({OPHTHALMOLOGY}))

    assert service.list_selectable_courses(actor=owner) == (
        SelectableCourse(OPHTHALMOLOGY, "Ophthalmology", (OPHTHALMOLOGY,), 0),
    )
    plan = service.plan_whole_course_selection(actor=owner, course_keys=(OPHTHALMOLOGY,))
    assert plan.dropped_refs == () and plan.course_selections == (NativeLibraryCourseSelection.from_values(
        course_ref=OPHTHALMOLOGY, private_resource_ids=[mine],
    ),)
    # Another enrolled student: no public content, no file of theirs -> nothing.
    assert service.list_selectable_courses(actor=other) == ()
    other_plan = service.plan_whole_course_selection(actor=other, course_keys=(OPHTHALMOLOGY,))
    assert other_plan.dropped_refs == (OPHTHALMOLOGY,) and other_plan.course_selections == ()
    # The owner without the course grant gets nothing either.
    assert service.list_selectable_courses(actor=LibraryActor("owner@example.com", frozenset(), frozenset())) == ()


def test_own_files_share_the_selection_bound_and_the_newest_are_kept(factory) -> None:
    """Chapters first; the files fill what is left of the fifty entries, newest first."""

    _seed(factory)
    _users(factory, "owner@example.com")
    chapters = WHOLE_COURSE_MAX_CHAPTERS - 2
    base = datetime(2026, 1, 1)
    with factory.begin() as session:
        for index in range(chapters - 1):  # plus the seed's ``chapter:phar-1``
            alias = f"chapter:phar-extra-{index:02d}"
            _chapter(session, PHARMACOLOGY, alias)
            _resource(session, PHARMACOLOGY, alias)
        files = [
            _own_file(session, PHARMACOLOGY, "owner@example.com", created_at=base.replace(day=day))
            for day in (1, 2, 3, 4)
        ]
    service = LibraryManagementService(factory)
    owner = LibraryActor("owner@example.com", frozenset(), frozenset({PHARMACOLOGY}))
    plan = service.plan_whole_course_selection(actor=owner, course_keys=(PHARMACOLOGY,))
    assert plan.over_limit is False
    (entry,) = plan.course_selections
    assert len(entry.chapter_refs) == chapters
    assert set(entry.private_resource_ids) == {str(files[3]), str(files[2])}
    service.validate_native_raven_multi_selection(actor=owner, course_selections=plan.course_selections)


def test_the_lesson_list_is_the_courses_lms_chapters_and_lessons_in_lms_order(factory) -> None:
    """2026-11-04: the names the app selects by come from here, with their LMS positions."""

    with factory.begin() as session:
        _course(session, ANATOMY, "Anatomy (LMS)", lms=ANATOMY)
        first = RagLibraryNode(source_system="lms", source_id="ch-1 Eye", source_context=ANATOMY,
                               local_alias="chapter:ch-1", kind="chapter", title="Eye", course_ref=ANATOMY, sort_order=1)
        second = RagLibraryNode(source_system="lms", source_id="ch-2 Lens", source_context=ANATOMY,
                                local_alias="chapter:ch-2", kind="chapter", title="Lens", display_title="العدسة",
                                course_ref=ANATOMY, sort_order=2)
        session.add_all([second, first])
        session.flush()
        session.add_all([
            RagLibraryNode(source_system="lms", source_id="l-2 Retina", source_context=ANATOMY, local_alias="lesson:l-2",
                           kind="lesson", title="Retina", course_ref=ANATOMY, parent_id=first.id, sort_order=2),
            RagLibraryNode(source_system="lms", source_id="l-1 Cornea", source_context=ANATOMY, local_alias="lesson:l-1",
                           kind="lesson", title="Cornea", course_ref=ANATOMY, parent_id=first.id, sort_order=1),
        ])
        _resource(session, ANATOMY, "chapter:ch-1")
        session.flush()
        session.query(RagLibraryResource).filter_by(chapter_ref="chapter:ch-1").update({"lesson_ref": "lesson:l-1"})
    service = LibraryManagementService(factory)
    student = LibraryActor("student", frozenset(), frozenset({ANATOMY}))

    chapters = service.list_course_lessons(actor=student, course_key=ANATOMY)
    assert [(c.chapter, c.title, c.chapter_number) for c in chapters] == [("ch-1 Eye", "Eye", 1), ("ch-2 Lens", "العدسة", 2)]
    assert [(lesson.lesson, lesson.lesson_number, lesson.has_material) for lesson in chapters[0].lessons] == [
        ("l-1 Cornea", 1, True), ("l-2 Retina", 2, False),
    ]
    assert chapters[1].lessons == ()
    outsider = LibraryActor("student", frozenset(), frozenset({PHYSIOLOGY}))
    assert service.list_course_lessons(actor=outsider, course_key=ANATOMY) is None
