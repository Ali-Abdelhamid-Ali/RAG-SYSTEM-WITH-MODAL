"""Convert a read-only academic export into explicit library-node inputs."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Iterable, Mapping

from .contracts import ACADEMIC_SNAPSHOT_SOURCE_SYSTEM, AcademicNodeInput, LibraryConflict, canonical_course_ref


@dataclass(frozen=True, slots=True)
class AcademicSnapshotResult:
    nodes: tuple[AcademicNodeInput, ...]
    missing_parent_source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MotcAcademicSnapshotResult:
    """Tree plus explicit source-link gaps from the M O T C read-only export."""

    nodes: tuple[AcademicNodeInput, ...]
    missing_chapter_links: tuple[str, ...]


def _alias(kind: str, *parts: str) -> str:
    return f"{kind}:{sha256('\x1f'.join(parts).encode()).hexdigest()}"


def build_academic_nodes(rows: Iterable[Mapping[str, object]], *, source_system: str = ACADEMIC_SNAPSHOT_SOURCE_SYSTEM) -> AcademicSnapshotResult:
    """Build Program→level→semester→course→chapter nodes from exported rows.

    Required row fields: ``program_id``, ``program_title``,
    ``curriculum_row_id`` (the Program Course row), ``course_id``,
    ``course_title``, and ``study_level``.  Semester is never inferred: an
    absent value is stored as ``unassigned`` and no invented semester node is
    created. Chapters require an explicit curriculum-row parent; missing or
    ambiguous links are reported instead of guessed.
    """
    prepared = list(rows)
    nodes: list[AcademicNodeInput] = []
    missing: list[str] = []
    seen_aliases: set[str] = set()
    # A flattened export may repeat one curriculum row for each linked
    # chapter.  Retain one immutable course definition and collect the
    # chapter rows separately; conflicting repeats are never last-write-wins.
    courses: dict[tuple[str, str], tuple[AcademicNodeInput, tuple[str, str, int, str, str]]] = {}

    for row in prepared:
        program = _field(row, "program_id")
        program_title = _field(row, "program_title")
        curriculum_id = _field(row, "curriculum_row_id")
        course_id = _field(row, "course_id")
        course_title = _field(row, "course_title")
        level = _level(row.get("study_level"))
        semester = _optional(row.get("semester_ref")) or "unassigned"
        program_alias = _alias("program", program)
        unknown_level = level == 0
        level_alias = _alias("unknown-level" if unknown_level else "level", program, str(level))
        semester_alias = _alias("semester", program, str(level), semester)
        course_ref = canonical_course_ref(program, level, semester, course_id)
        course_alias = _alias("course", program, curriculum_id)
        if program_alias not in seen_aliases:
            nodes.append(AcademicNodeInput(source_system, program, program_alias, "program", program_title, source_context="program-root"))
            seen_aliases.add(program_alias)
        if level_alias not in seen_aliases:
            nodes.append(AcademicNodeInput(source_system, f"{program}:{level}", level_alias, "year", "Unassigned level" if unknown_level else f"Level {level}", source_context=program, parent_alias=program_alias, study_level=level))
            seen_aliases.add(level_alias)
        if semester != "unassigned" and semester_alias not in seen_aliases:
            nodes.append(AcademicNodeInput(source_system, f"{program}:{level}:{semester}", semester_alias, "semester", semester, source_context=program, parent_alias=level_alias, study_level=level, semester_ref=semester))
            seen_aliases.add(semester_alias)
        definition = (course_title, course_id, level, semester, course_ref)
        key = (program, curriculum_id)
        prior = courses.get(key)
        if prior is not None:
            if prior[1] != definition:
                raise LibraryConflict("academic snapshot conflicts on a repeated curriculum row")
            continue
        node = AcademicNodeInput(source_system, curriculum_id, course_alias, "course", course_title, source_context=program, parent_alias=semester_alias if semester != "unassigned" else level_alias, course_ref=course_ref, course_source_id=course_id, study_level=level, semester_ref=semester)
        nodes.append(node)
        seen_aliases.add(course_alias)
        courses[key] = (node, definition)

    for row in prepared:
        chapter_id = _optional(row.get("chapter_id"))
        if chapter_id is None:
            continue
        program = _field(row, "program_id")
        curriculum_id = _optional(row.get("parent_curriculum_row_id"))
        course = courses.get((program, curriculum_id or ""))
        if course is None:
            missing.append(f"{program}:{chapter_id}")
            continue
        parent = course[0]
        title = _field(row, "chapter_title")
        # The same LMS chapter may legitimately occur in more than one
        # curriculum context, so bind it to its explicit parent row.
        alias = _alias("chapter", program, curriculum_id or "", chapter_id)
        if alias in seen_aliases:
            raise LibraryConflict("academic snapshot repeats a chapter alias")
        # A shared LMS chapter can be linked under two curriculum rows in one
        # program.  Its durable source identity must include that explicit
        # parent context rather than collapsing two tree placements.
        chapter_context = _alias("chapter-context", program, curriculum_id or "")
        nodes.append(AcademicNodeInput(source_system, chapter_id, alias, "chapter", title, source_context=chapter_context, parent_alias=parent.local_alias, course_ref=parent.course_ref, course_source_id=parent.course_source_id, study_level=parent.study_level, semester_ref=parent.semester_ref))
        seen_aliases.add(alias)
    return AcademicSnapshotResult(tuple(nodes), tuple(missing))


def build_motc_academic_snapshot(
    *,
    programs: Iterable[Mapping[str, object]],
    program_courses: Iterable[Mapping[str, object]],
    courses: Iterable[Mapping[str, object]],
    course_chapters: Iterable[Mapping[str, object]],
) -> MotcAcademicSnapshotResult:
    """Adapt only documented M O T C catalog records into explicit nodes.

    ``Program Course`` is the authoritative curriculum context.  Chapters are
    attached only through an exact Course ``lms_course`` or explicit
    ``custom_lms_course`` value; neither a course name nor a program year is
    used as a substitute for a missing source link.

    **Superseded for chapters by decision ق-W (M13).**  This adapter hangs an
    LMS ``Course Chapter`` below the course node of *every* programme that
    lists the course (``chapter_context`` per programme).  Since ق-W, LMS
    chapters and lessons live once, below the canonical LMS course node that
    ``lms_import.import_lms_catalog`` owns, and the programme course nodes only
    gain its ``lms_course_ref``.  Running this adapter with ``course_chapters``
    beside the LMS importer would show every chapter twice in a student's
    tree.  It has no live caller; a future one must pass no chapters (or the
    chapter rows must be dropped from it) before it runs next to the LMS sync.
    """
    titles = {
        _field(row, "name"): _optional(row.get("program_name")) or _field(row, "name")
        for row in programs
    }
    course_by_id = {_field(row, "name"): row for row in courses}
    chapters_by_lms: dict[str, list[Mapping[str, object]]] = {}
    for chapter in course_chapters:
        lms_course = _optional(chapter.get("course"))
        if lms_course is not None:
            chapters_by_lms.setdefault(lms_course, []).append(chapter)

    flattened: list[dict[str, object]] = []
    missing: list[str] = []
    for row in program_courses:
        if _field(row, "parenttype") != "Program":
            continue
        program_id = _field(row, "parent")
        program_title = titles.get(program_id)
        if program_title is None:
            raise LibraryConflict("academic snapshot curriculum program is not exported")
        curriculum_id = _field(row, "name")
        course_id = _field(row, "course")
        course = course_by_id.get(course_id)
        if course is None:
            raise LibraryConflict("academic snapshot curriculum course is not exported")
        course_title = _optional(row.get("course_name")) or _optional(course.get("custom_course_name_ar")) or _optional(course.get("course_name")) or course_id
        level = row.get("program_year")
        semester = row.get("semester")
        # Database numeric fields become explicit string identifiers only at
        # the adapter boundary; the tree builder still validates the level.
        semester_ref = str(semester) if semester not in (None, "", 0, "0") else None
        base = {
            "program_id": program_id,
            "program_title": program_title,
            "curriculum_row_id": curriculum_id,
            "course_id": course_id,
            "course_title": course_title,
            "study_level": level,
            "semester_ref": semester_ref,
        }
        direct_lms = _optional(course.get("lms_course"))
        override_lms = _optional(row.get("custom_lms_course"))
        if direct_lms is not None and override_lms is not None and direct_lms != override_lms:
            missing.append(f"{curriculum_id}:conflicting_lms_link")
            flattened.append(base)
            continue
        linked_lms = override_lms or direct_lms
        linked_chapters = chapters_by_lms.get(linked_lms or "", ())
        if not linked_chapters:
            missing.append(f"{curriculum_id}:no_explicit_chapter_link")
            flattened.append(base)
            continue
        for chapter in linked_chapters:
            flattened.append(base | {
                "chapter_id": _field(chapter, "name"),
                "chapter_title": _optional(chapter.get("title")) or _field(chapter, "name"),
                "parent_curriculum_row_id": curriculum_id,
            })
    tree = build_academic_nodes(flattened, source_system=ACADEMIC_SNAPSHOT_SOURCE_SYSTEM)
    return MotcAcademicSnapshotResult(tree.nodes, tuple(sorted(set((*tree.missing_parent_source_ids, *missing)))))


def _field(row: Mapping[str, object], name: str) -> str:
    value = _optional(row.get(name))
    if value is None:
        raise LibraryConflict(f"academic snapshot {name} is required")
    return value


def _optional(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise LibraryConflict("academic snapshot field is invalid")
    return value.strip()


def _level(value: object) -> int:
    if isinstance(value, bool):
        raise LibraryConflict("academic snapshot study level is invalid")
    try:
        # Do not silently truncate a source value such as 1.5 into the
        # academic level 1.  The source must state an exact integral level.
        parsed = Decimal(str(value).strip()) if isinstance(value, str) else Decimal(value)
    except (TypeError, ValueError, InvalidOperation) as error:
        raise LibraryConflict("academic snapshot study level is invalid") from error
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise LibraryConflict("academic snapshot study level is invalid")
    level = int(parsed)
    if not 0 <= level <= 20:
        raise LibraryConflict("academic snapshot study level is invalid")
    return level
