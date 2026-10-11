from __future__ import annotations

from decimal import Decimal

import pytest

from scr.stores.library.academic_snapshot import build_academic_nodes, build_motc_academic_snapshot
from scr.stores.library.contracts import LibraryConflict, canonical_course_ref


def test_snapshot_builds_explicit_ancestors_and_reports_missing_chapter_link_without_inference() -> None:
    result = build_academic_nodes((
        {"program_id": "optometry binocular", "program_title": "Binocular", "curriculum_row_id": "pc-a", "course_id": "shared-course", "course_title": "Optics", "study_level": 2, "semester_ref": "1", "chapter_id": "c1", "chapter_title": "Lens", "parent_curriculum_row_id": "pc-a"},
        {"program_id": "optometry lenses", "program_title": "Lenses", "curriculum_row_id": "pc-b", "course_id": "shared-course", "course_title": "Optics", "study_level": 2, "semester_ref": "1", "chapter_id": "orphan", "chapter_title": "No parent", "parent_curriculum_row_id": "absent"},
    ))
    kinds = [node.kind for node in result.nodes]
    assert kinds.count("program") == 2 and kinds.count("year") == 2 and kinds.count("semester") == 2
    courses = [node for node in result.nodes if node.kind == "course"]
    assert len(courses) == 2 and courses[0].course_ref != courses[1].course_ref
    chapter = next(node for node in result.nodes if node.kind == "chapter")
    assert chapter.course_ref == courses[0].course_ref and chapter.parent_alias == courses[0].local_alias
    assert result.missing_parent_source_ids == ("optometry lenses:orphan",)


def test_snapshot_accepts_multiple_explicit_chapters_for_one_curriculum_row_and_marks_level_zero_unknown() -> None:
    base = {
        "program_id": "demo", "program_title": "Demo", "curriculum_row_id": "pc-demo",
        "course_id": "course-demo", "course_title": "Demo course", "study_level": 0,
        "parent_curriculum_row_id": "pc-demo",
    }
    result = build_academic_nodes((
        base | {"chapter_id": "chapter-a", "chapter_title": "A"},
        base | {"chapter_id": "chapter-b", "chapter_title": "B"},
    ))
    courses = [node for node in result.nodes if node.kind == "course"]
    chapters = [node for node in result.nodes if node.kind == "chapter"]
    years = [node for node in result.nodes if node.kind == "year"]
    assert len(courses) == 1 and len(chapters) == 2
    assert {chapter.parent_alias for chapter in chapters} == {courses[0].local_alias}
    assert years[0].title == "Unassigned level"
    assert result.missing_parent_source_ids == ()


def test_snapshot_rejects_conflicting_repeat_for_the_same_curriculum_row() -> None:
    row = {
        "program_id": "program", "program_title": "Program", "curriculum_row_id": "pc-1",
        "course_id": "course", "course_title": "Course", "study_level": 1,
    }
    with pytest.raises(LibraryConflict, match="conflicts"):
        build_academic_nodes((row, row | {"course_title": "Changed"}))


@pytest.mark.parametrize("invalid", [True, 1.5, "1.5", float("nan"), float("inf"), Decimal("2.25")])
def test_snapshot_rejects_non_integral_or_nonfinite_explicit_study_levels(invalid: object) -> None:
    row = {
        "program_id": "program", "program_title": "Program", "curriculum_row_id": "pc-1",
        "course_id": "course", "course_title": "Course", "study_level": invalid,
    }

    with pytest.raises(LibraryConflict, match="study level"):
        build_academic_nodes((row,))


def test_canonical_course_ref_rejects_boolean_study_levels() -> None:
    with pytest.raises(LibraryConflict, match="study level"):
        canonical_course_ref("program", True, "term-1", "course")


def test_motc_adapter_uses_only_explicit_lms_links_and_reports_unlinked_curriculum_rows() -> None:
    result = build_motc_academic_snapshot(
        programs=({"name": "program", "program_name": "Program"},),
        program_courses=(
            {"name": "pc-linked", "parent": "program", "parenttype": "Program", "course": "course-linked", "course_name": "Linked", "program_year": 1, "semester": 1, "custom_lms_course": None},
            {"name": "pc-gap", "parent": "program", "parenttype": "Program", "course": "course-gap", "course_name": "Gap", "program_year": 1, "semester": 1, "custom_lms_course": None},
        ),
        courses=(
            {"name": "course-linked", "course_name": "Linked", "custom_course_name_ar": None, "lms_course": "lms-linked"},
            {"name": "course-gap", "course_name": "Gap", "custom_course_name_ar": None, "lms_course": None},
        ),
        course_chapters=({"name": "chapter-1", "title": "Chapter", "course": "lms-linked"},),
    )
    assert len([node for node in result.nodes if node.kind == "course"]) == 2
    assert len([node for node in result.nodes if node.kind == "chapter"]) == 1
    assert result.missing_chapter_links == ("pc-gap:no_explicit_chapter_link",)


def test_snapshot_keeps_a_shared_lms_chapter_distinct_in_each_curriculum_context() -> None:
    result = build_motc_academic_snapshot(
        programs=({"name": "program", "program_name": "Program"},),
        program_courses=(
            {"name": "pc-a", "parent": "program", "parenttype": "Program", "course": "course-a", "course_name": "A", "program_year": 1, "semester": 1, "custom_lms_course": None},
            {"name": "pc-b", "parent": "program", "parenttype": "Program", "course": "course-b", "course_name": "B", "program_year": 1, "semester": 1, "custom_lms_course": None},
        ),
        courses=(
            {"name": "course-a", "course_name": "A", "custom_course_name_ar": None, "lms_course": "shared-lms"},
            {"name": "course-b", "course_name": "B", "custom_course_name_ar": None, "lms_course": "shared-lms"},
        ),
        course_chapters=({"name": "chapter-shared", "title": "Shared", "course": "shared-lms"},),
    )
    chapters = [node for node in result.nodes if node.kind == "chapter"]
    assert len(chapters) == 2
    assert len({chapter.source_context for chapter in chapters}) == 2
