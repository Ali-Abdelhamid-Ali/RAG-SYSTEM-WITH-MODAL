"""The LMS catalogue importer (M13, T11): ``scr/stores/library/lms_import.py``.

The importer runs against the real contract models (``LmsCatalogPage``,
``LmsNode``), which satisfy its local Protocols structurally, and against the
guarded disposable MariaDB at the migrated head for every test that writes
(they request ``migrated_native_schema`` and are marked ``non_rag_mariadb``
automatically).  The pure tests at the top need no database.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.integrations.lms_contract import LmsCatalogPage, LmsNode
from scr.stores.library.academic_import import import_academic_snapshot
from scr.stores.library.academic_snapshot import build_academic_nodes
from scr.stores.library.contracts import (
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    ResourceDraft,
    canonical_lms_course_ref,
)
from scr.stores.library.core import LibraryRepository
from scr.stores.library.lms_import import (
    LmsCatalogNodeLike,
    LmsCatalogPageLike,
    LmsKindCounts,
    LmsNodeRef,
    import_lms_catalog,
    lms_node_alias,
)

MODERATOR = LibraryActor("moderator", frozenset({"moderator"}), frozenset())
STUDENT = LibraryActor("student", frozenset(), frozenset())
MODIFIED = datetime(2026, 10, 1, 12, 0, 0, 250000, tzinfo=timezone(timedelta(hours=3)))
ANATOMY = canonical_lms_course_ref("anatomy")


def _node(kind: str, name: str, parent: str | None = None, *, title: str | None = None, order: int = 0,
          published: bool | None = None, education_course: str | None = None, programs: tuple[str, ...] = (),
          modified: datetime = MODIFIED) -> LmsNode:
    doctype = {"course": "LMS Course", "chapter": "Course Chapter", "lesson": "Course Lesson"}[kind]
    title = title or name.title()
    digest = sha256(f"{kind}|{name}|{parent}|{title}|{order}|{published}".encode()).hexdigest()
    return LmsNode(
        doctype=doctype, name=name, kind=kind, parent=parent, title=title, title_ar=None, sort_order=order,
        published=(True if published is None else published) if kind == "course" else None,
        modified=modified, digest=digest,
        education_course=education_course if kind == "course" else None, programs=programs if kind == "course" else (),
    )


def _tree(*, lessons: tuple[tuple[str, str, int], ...] | None = None, **course) -> list[LmsNode]:
    """One course ``anatomy`` with chapters ``ch1``/``ch2`` and lessons ``l1``..``l3``."""
    lessons = lessons if lessons is not None else (("l1", "ch1", 1), ("l2", "ch1", 2), ("l3", "ch2", 1))
    return [
        _node("course", "anatomy", **course),
        _node("chapter", "ch1", "anatomy", order=1),
        _node("chapter", "ch2", "anatomy", order=2),
        *(_node("lesson", name, chapter, order=order) for name, chapter, order in lessons),
    ]


def _pages(items: list[LmsNode], *, size: int = 2) -> list[LmsCatalogPage]:
    chunks = [items[index:index + size] for index in range(0, len(items), size)] or [[]]
    return [
        LmsCatalogPage(contract_version="lms-read-v1", items=tuple(chunk), next_cursor=None if index == len(chunks) - 1 else f"c{index}")
        for index, chunk in enumerate(chunks)
    ]


# --------------------------------------------------------------------------
# Pure
# --------------------------------------------------------------------------


def test_the_contract_models_satisfy_the_local_protocols() -> None:
    page = _pages(_tree(), size=10)[0]
    node: LmsCatalogNodeLike = page.items[0]
    typed_page: LmsCatalogPageLike = page
    assert typed_page.next_cursor is None
    assert {name for name in LmsCatalogNodeLike.__protocol_attrs__} <= set(LmsNode.model_fields)
    assert {name for name in LmsCatalogPageLike.__protocol_attrs__} <= set(LmsCatalogPage.model_fields)
    assert node.kind == "course"


def test_the_alias_is_deterministic_per_kind_and_name() -> None:
    assert lms_node_alias("lesson", "l1") == lms_node_alias("lesson", "l1")
    assert lms_node_alias("lesson", "l1") != lms_node_alias("chapter", "l1")
    assert lms_node_alias("lesson", "l1").startswith("lms:lesson:")
    assert len(lms_node_alias("course", "x" * 140)) <= 255
    for kind, name in (("program", "x"), ("lesson", ""), ("lesson", "x ")):
        with pytest.raises(LibraryConflict):
            lms_node_alias(kind, name)


class _Repository:
    """Refuses any write: the pure refusals below must fail before touching it."""

    def __getattr__(self, name):  # pragma: no cover - reached only on a regression
        raise AssertionError(f"repository.{name} must not be reached")


@pytest.mark.parametrize("pages, message", [
    ([], "incomplete"),
    ([LmsCatalogPage(contract_version="lms-read-v1", items=(_node("course", "anatomy"),), next_cursor="more")], "incomplete"),
    ([*_pages([_node("course", "anatomy")]), *_pages([_node("course", "physiology")])], "after its last page"),
    ([
        LmsCatalogPage(contract_version="lms-read-v1", items=(_node("course", "anatomy"),), next_cursor="c1"),
        LmsCatalogPage(contract_version="lms-read-v1", items=(_node("course", "anatomy"),), next_cursor=None),
    ], "repeats a node"),
])
def test_a_catalogue_that_is_not_provably_complete_and_unique_is_refused_before_any_write(pages, message) -> None:
    with pytest.raises(LibraryConflict, match=message):
        import_lms_catalog(repository=_Repository(), actor=MODERATOR, pages=pages)


# --------------------------------------------------------------------------
# MariaDB
# --------------------------------------------------------------------------


@pytest.fixture
def session(migrated_native_schema):
    session = Session(migrated_native_schema)
    session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('moderator')"))
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _import(session: Session, items: list[LmsNode], **kwargs):
    summary = import_lms_catalog(repository=LibraryRepository(session), actor=MODERATOR, pages=_pages(items, **kwargs))
    session.commit()
    session.expire_all()
    return summary


def _lms_rows(session: Session) -> dict[tuple[str, str], RagLibraryNode]:
    rows = session.scalars(select(RagLibraryNode).where(RagLibraryNode.source_system == "lms")).all()
    return {(row.kind, row.source_id): row for row in rows}


def _snapshot(rows: dict[tuple[str, str], RagLibraryNode]) -> dict[tuple[str, str], tuple]:
    return {
        key: (row.id, row.local_alias, row.title, row.parent_id, row.course_ref, row.lms_course_ref, row.sort_order,
              row.source_modified, row.source_digest, row.source_context)
        for key, row in rows.items()
    }


def test_the_first_import_builds_one_canonical_tree_and_a_second_changes_nothing(session) -> None:
    first = _import(session, _tree())
    assert (first.course, first.chapter, first.lesson) == (
        LmsKindCounts(created=1), LmsKindCounts(created=2), LmsKindCounts(created=3),
    )
    assert (first.missing, first.moved, first.orphaned, first.unpublished_courses) == ((), (), (), ())
    rows = _lms_rows(session)
    course, ch1, l1 = rows[("course", "anatomy")], rows[("chapter", "ch1")], rows[("lesson", "l1")]
    assert (course.parent_id, course.course_ref, course.lms_course_ref, course.source_context) == (None, ANATOMY, ANATOMY, "LMS Course")
    assert (ch1.parent_id, ch1.course_ref, ch1.lms_course_ref, ch1.source_context, ch1.sort_order) == (
        course.id, ANATOMY, ANATOMY, "Course Chapter", 1,
    )
    assert (l1.parent_id, l1.course_ref, l1.lms_course_ref, l1.source_context, l1.local_alias) == (
        ch1.id, ANATOMY, ANATOMY, "Course Lesson", lms_node_alias("lesson", "l1"),
    )
    # Naive UTC, microseconds kept.
    assert l1.source_modified == datetime(2026, 10, 1, 9, 0, 0, 250000)
    before = _snapshot(rows)

    again = _import(session, _tree(), size=4)
    assert (again.course, again.chapter, again.lesson) == (
        LmsKindCounts(unchanged=1), LmsKindCounts(unchanged=2), LmsKindCounts(unchanged=3),
    )
    assert _snapshot(_lms_rows(session)) == before


def test_a_new_order_and_title_update_in_place_and_keep_the_identity(session) -> None:
    _import(session, _tree())
    before = _snapshot(_lms_rows(session))
    items = [
        _node("course", "anatomy", title="Human Anatomy"),
        _node("chapter", "ch1", "anatomy", order=2),
        _node("chapter", "ch2", "anatomy", order=1),
        _node("lesson", "l1", "ch1", order=2, title="Upper limb"),
        _node("lesson", "l2", "ch1", order=1),
        _node("lesson", "l3", "ch2", order=1, modified=MODIFIED + timedelta(days=1)),
    ]
    summary = _import(session, items)
    assert (summary.course, summary.chapter, summary.lesson) == (
        LmsKindCounts(updated=1), LmsKindCounts(updated=2), LmsKindCounts(updated=3),
    )
    after = _snapshot(_lms_rows(session))
    for key in before:
        # id, alias, parent, course keys and context are identity.
        assert (after[key][0], after[key][1], after[key][3], after[key][4], after[key][5], after[key][9]) == (
            before[key][0], before[key][1], before[key][3], before[key][4], before[key][5], before[key][9],
        )
    rows = _lms_rows(session)
    assert rows[("course", "anatomy")].title == "Human Anatomy"
    assert (rows[("chapter", "ch1")].sort_order, rows[("chapter", "ch2")].sort_order) == (2, 1)
    assert (rows[("lesson", "l1")].title, rows[("lesson", "l1")].sort_order, rows[("lesson", "l2")].sort_order) == ("Upper limb", 2, 1)
    assert rows[("lesson", "l3")].source_modified == datetime(2026, 10, 2, 9, 0, 0, 250000)


def test_a_new_lesson_is_created_and_the_rest_stay_unchanged(session) -> None:
    _import(session, _tree())
    summary = _import(session, _tree(lessons=(("l1", "ch1", 1), ("l2", "ch1", 2), ("l3", "ch2", 1), ("l4", "ch2", 2))))
    assert (summary.chapter, summary.lesson) == (LmsKindCounts(unchanged=2), LmsKindCounts(created=1, unchanged=3))
    rows = _lms_rows(session)
    assert rows[("lesson", "l4")].parent_id == rows[("chapter", "ch2")].id


def test_a_vanished_lesson_is_reported_missing_and_never_deleted_with_its_resource(session) -> None:
    _import(session, _tree())
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=MODERATOR, draft=ResourceDraft(
        scope="public", course_ref=ANATOMY, chapter_ref=lms_node_alias("chapter", "ch1"), title="L1 notes",
        original_digest=sha256(b"body").hexdigest(), retention="academic_ephemeral", component="notes",
        lesson_ref=lms_node_alias("lesson", "l1"), lms_source_key="Course Lesson:l1:body",
    ))
    session.commit()
    summary = _import(session, _tree(lessons=(("l2", "ch1", 2), ("l3", "ch2", 1))))
    assert summary.lesson == LmsKindCounts(unchanged=2, missing=1)
    assert summary.missing == (LmsNodeRef("lesson", "l1", lms_node_alias("lesson", "l1")),)
    assert ("lesson", "l1") in _lms_rows(session)
    assert session.get(RagLibraryResource, resource.id).lesson_ref == lms_node_alias("lesson", "l1")
    # Reappearing is unchanged, not created: the node was never removed.
    back = _import(session, _tree())
    assert back.lesson == LmsKindCounts(unchanged=3)


def test_an_unpublished_course_is_kept_and_its_old_chapters_and_lessons_are_missing(session) -> None:
    _import(session, _tree())
    summary = _import(session, [_node("course", "anatomy", published=False)])
    assert summary.unpublished_courses == (LmsNodeRef("course", "anatomy", lms_node_alias("course", "anatomy")),)
    assert summary.course == LmsKindCounts(updated=1)
    assert (summary.chapter, summary.lesson) == (LmsKindCounts(missing=2), LmsKindCounts(missing=3))
    assert [node.kind for node in summary.missing] == ["chapter", "chapter", "lesson", "lesson", "lesson"]


def test_a_moved_lesson_keeps_its_placement_and_is_reported(session) -> None:
    _import(session, _tree())
    before = _snapshot(_lms_rows(session))
    summary = _import(session, _tree(lessons=(("l1", "ch2", 1), ("l2", "ch1", 2), ("l3", "ch2", 1))))
    assert summary.moved == (LmsNodeRef("lesson", "l1", lms_node_alias("lesson", "l1")),)
    assert summary.lesson == LmsKindCounts(unchanged=2)
    assert summary.missing == ()
    assert _snapshot(_lms_rows(session)) == before


def test_a_moved_chapter_blocks_its_lessons_and_a_listed_orphan_is_skipped(session) -> None:
    _import(session, _tree())
    _import(session, [_node("course", "physiology")])
    items = [
        _node("course", "anatomy"), _node("course", "physiology"),
        _node("chapter", "ch1", "anatomy", order=1),
        _node("chapter", "ch2", "physiology", order=2),  # moved to another course
        _node("lesson", "l1", "ch1", order=1), _node("lesson", "l2", "ch1", order=2),
        _node("lesson", "l3", "ch2", order=1),  # below the moved chapter
        _node("lesson", "l9", "ghost", order=1),  # its chapter is not listed
    ]
    summary = _import(session, items)
    assert [ref.name for ref in summary.moved] == ["ch2", "l3"]
    assert summary.orphaned == (LmsNodeRef("lesson", "l9", lms_node_alias("lesson", "l9")),)
    assert summary.missing == ()
    rows = _lms_rows(session)
    assert rows[("chapter", "ch2")].parent_id == rows[("course", "anatomy")].id
    assert ("lesson", "l9") not in rows


def test_a_course_shared_by_two_programmes_is_one_node_and_links_both_programme_courses(session) -> None:
    repository = LibraryRepository(session)
    rows = [
        {"program_id": program, "program_title": program, "curriculum_row_id": f"PC-{program}", "course_id": "ANAT-101",
         "course_title": "Anatomy", "study_level": 1, "semester_ref": "S1"}
        for program in ("MBBCh", "Dentistry", "Pharmacy")
    ]
    import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=build_academic_nodes(rows).nodes)
    session.commit()
    programme_courses = {
        row.source_context: row for row in session.scalars(select(RagLibraryNode).where(
            RagLibraryNode.source_system == "motc", RagLibraryNode.kind == "course"))
    }
    course_refs = {program: row.course_ref for program, row in programme_courses.items()}

    summary = _import(session, _tree(education_course="ANAT-101", programs=("MBBCh", "Dentistry")))
    assert (summary.education_linked, summary.education_link_unchanged, summary.education_link_conflicts) == (2, 0, 0)
    assert session.scalar(select(func.count()).select_from(RagLibraryNode).where(
        RagLibraryNode.kind == "course", RagLibraryNode.lms_course_ref == ANATOMY, RagLibraryNode.source_system == "lms",
    )) == 1
    # Lessons exist once, under the canonical course only.
    assert session.scalar(select(func.count()).select_from(RagLibraryNode).where(RagLibraryNode.kind == "lesson")) == 3
    linked = {
        row.source_context: row for row in session.scalars(select(RagLibraryNode).where(
            RagLibraryNode.source_system == "motc", RagLibraryNode.kind == "course"))
    }
    assert {program: row.lms_course_ref for program, row in linked.items()} == {
        "MBBCh": ANATOMY, "Dentistry": ANATOMY, "Pharmacy": None,
    }
    # The programme key is never touched.
    assert {program: row.course_ref for program, row in linked.items()} == course_refs

    again = _import(session, _tree(education_course="ANAT-101", programs=()))
    # No programme filter: the third programme gains the key, the two keep it.
    assert (again.education_linked, again.education_link_unchanged, again.education_link_conflicts) == (1, 2, 0)


def test_a_programme_course_bound_to_another_lms_course_is_a_conflict_and_is_not_rebound(session) -> None:
    repository = LibraryRepository(session)
    rows = [{"program_id": "MBBCh", "program_title": "Medicine", "curriculum_row_id": "PC-1", "course_id": "ANAT-101",
             "course_title": "Anatomy", "study_level": 1, "semester_ref": "S1"}]
    import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=build_academic_nodes(rows).nodes)
    session.commit()
    _import(session, [_node("course", "old-anatomy", education_course="ANAT-101")])
    summary = _import(session, _tree(education_course="ANAT-101"))
    assert (summary.education_linked, summary.education_link_conflicts) == (0, 1)
    programme = session.scalar(select(RagLibraryNode).where(RagLibraryNode.source_system == "motc", RagLibraryNode.kind == "course"))
    assert programme.lms_course_ref == canonical_lms_course_ref("old-anatomy")


def test_only_a_moderator_imports_the_catalogue(session) -> None:
    with pytest.raises(LibraryAccessDenied):
        import_lms_catalog(repository=LibraryRepository(session), actor=STUDENT, pages=_pages(_tree()))


def test_a_non_lms_importer_still_cannot_change_a_title(session) -> None:
    """The LMS title refresh is scoped to ``source_system="lms"``."""
    repository = LibraryRepository(session)
    rows = [{"program_id": "MBBCh", "program_title": "Medicine", "curriculum_row_id": "PC-1", "course_id": "ANAT-101",
             "course_title": "Anatomy", "study_level": 1, "semester_ref": "S1"}]
    import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=build_academic_nodes(rows).nodes)
    renamed = [{**rows[0], "course_title": "Renamed"}]
    with pytest.raises(LibraryConflict, match="immutable"):
        import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=build_academic_nodes(renamed).nodes)


def test_a_chapter_listed_under_an_unpublished_course_is_orphaned_not_imported(session) -> None:
    """The contract lists an unpublished course alone; a bridge that breaks that is not trusted."""
    summary = _import(session, [_node("course", "anatomy", published=False), _node("chapter", "ch1", "anatomy", order=1)])
    assert summary.orphaned == (LmsNodeRef("chapter", "ch1", lms_node_alias("chapter", "ch1")),)
    assert summary.chapter == LmsKindCounts()
    assert ("chapter", "ch1") not in _lms_rows(session)


def test_modified_timestamps_are_compared_in_utc(session) -> None:
    _import(session, _tree())
    same_instant = MODIFIED.astimezone(UTC)
    summary = _import(session, [
        _node("course", "anatomy", modified=same_instant),
        _node("chapter", "ch1", "anatomy", order=1), _node("chapter", "ch2", "anatomy", order=2),
        _node("lesson", "l1", "ch1", order=1), _node("lesson", "l2", "ch1", order=2), _node("lesson", "l3", "ch2", order=1),
    ])
    assert summary.course == LmsKindCounts(unchanged=1)
