"""LMS lessons, components and source keys in the library core (M13, T8).

``scr/stores/library/core.py`` behaviour added with revision
``20261017_library_lms_content``: the ``lesson`` node kind and its placement
rule, the LMS node facts (identity vs refreshable), LMS resources (public
only, closed component vocabulary, one resource per ``lms_source_key``), the
version-only job vocabulary, and the display titles a claimed index job
carries into the Qdrant payload.  Kept apart from ``test_core.py`` so the
parallel M13 passes that extend that file do not collide.  Everything runs on
the guarded disposable MariaDB at the migrated head, like ``test_core.py``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from scr.DB.models.rag_library import RagLibraryNode, RagLibraryResource
from scr.stores.library.contracts import (
    AcademicNodeInput,
    LMS_SYNC_APPROVER,
    LibraryActor,
    LibraryConflict,
    ResourceDraft,
    SourceVersionDraft,
    canonical_lms_course_ref,
)
from scr.stores.library.academic_import import import_academic_snapshot
from scr.stores.library.academic_snapshot import build_academic_nodes
from scr.stores.library.core import LibraryRepository

pytestmark = pytest.mark.non_rag_mariadb

MODERATOR = LibraryActor("moderator", frozenset({"moderator"}), frozenset())
STUDENT = LibraryActor("student", frozenset(), frozenset({"course/oph"}))
# Only the LMS sync stages a version of an LMS resource (M13 T12, ق-D).
SYNC = LibraryActor(LMS_SYNC_APPROVER, frozenset({"moderator"}), frozenset())
LMS_COURSE = canonical_lms_course_ref("OPH-101")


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


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _node(kind: str, alias: str, *, parent: str | None = None, **extra) -> AcademicNodeInput:
    fields = {
        "source_system": "lms", "source_id": alias, "local_alias": alias, "kind": kind, "title": alias.title(),
        "parent_alias": parent, "course_ref": "course/oph" if kind in {"course", "chapter", "lesson"} else None,
        "lms_course_ref": LMS_COURSE if kind in {"course", "chapter", "lesson"} else None,
    }
    fields.update(extra)
    return AcademicNodeInput(**fields)


def _tree(repository: LibraryRepository, *, lessons: bool = False) -> None:
    repository.import_academic_node(actor=MODERATOR, node=_node("course", "oph", title="Ophthalmology"))
    repository.import_academic_node(actor=MODERATOR, node=_node("chapter", "oph/ch1", parent="oph", sort_order=1))
    if lessons:
        # A resource's ``lesson_ref`` must name an imported lesson of its own
        # chapter and course: two lessons under ch1, one under ch2.
        repository.import_academic_node(actor=MODERATOR, node=_node("chapter", "oph/ch2", parent="oph", sort_order=2))
        for alias, chapter in (("oph/ch1/l1", "oph/ch1"), ("oph/ch1/l2", "oph/ch1"), ("oph/ch2/l3", "oph/ch2")):
            repository.import_academic_node(actor=MODERATOR, node=_node("lesson", alias, parent=chapter))


def _lms_draft(**extra) -> ResourceDraft:
    fields = {
        "scope": "public", "course_ref": LMS_COURSE, "chapter_ref": "oph/ch1", "title": "Lecture 1 notes",
        "original_digest": _digest("body"), "retention": "academic_ephemeral",
        "component": "notes", "lesson_ref": "oph/ch1/l1", "lms_source_key": "Course Lesson:L1:body",
        "source_digest": _digest("body"), "source_modified": datetime(2026, 10, 1, 9, 30, tzinfo=UTC),
    }
    fields.update(extra)
    return ResourceDraft(**fields)


def test_a_lesson_is_imported_under_a_chapter_of_its_course_with_its_lms_facts(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository)
    modified = datetime(2026, 10, 1, 12, 0, 0, 123456, tzinfo=timezone(timedelta(hours=3)))
    lesson = repository.import_academic_node(actor=MODERATOR, node=_node(
        "lesson", "oph/ch1/l1", parent="oph/ch1", title="Cornea", sort_order=3,
        source_modified=modified, source_digest=_digest("catalogue-row"),
    ))
    session.commit()
    stored = session.get(RagLibraryNode, lesson.id)
    assert stored.kind == "lesson"
    assert stored.parent_id == session.scalar(select(RagLibraryNode.id).where(RagLibraryNode.local_alias == "oph/ch1"))
    assert (stored.sort_order, stored.source_digest, stored.lms_course_ref) == (3, _digest("catalogue-row"), LMS_COURSE)
    # Stored as the naive UTC value every library column holds, microseconds kept.
    assert stored.source_modified == datetime(2026, 10, 1, 9, 0, 0, 123456)


@pytest.mark.parametrize("parent, overrides, message", [
    (None, {}, "under a chapter"),
    ("oph", {}, "under a chapter"),
    ("oph/ch1", {"course_ref": "course/other"}, "chapter's course"),
    ("oph/ch1", {"course_ref": None}, "chapter's course"),
    ("oph/ch1", {"lms_course_ref": canonical_lms_course_ref("OTHER")}, "chapter's LMS course"),
    ("oph/ch1", {"lms_course_ref": None}, "chapter's LMS course"),
])
def test_a_lesson_anywhere_but_directly_under_its_own_chapter_is_refused(session, parent, overrides, message) -> None:
    repository = LibraryRepository(session)
    _tree(repository)
    with pytest.raises(LibraryConflict, match=message):
        repository.import_academic_node(actor=MODERATOR, node=_node("lesson", "oph/ch1/l1", parent=parent, **overrides))


@pytest.mark.parametrize("overrides, message", [
    ({"sort_order": -1}, "order"),
    ({"sort_order": True}, "order"),
    ({"sort_order": 1_000_001}, "order"),
    ({"source_digest": "ABC"}, "source digest"),
    ({"source_modified": "2026-10-01"}, "source timestamp"),
    ({"lms_course_ref": "   "}, "LMS course reference"),
    # Only the shape ``canonical_lms_course_ref`` produces is an LMS course key.
    ({"lms_course_ref": "OPH-101"}, "LMS course reference"),
    ({"lms_course_ref": "course/" + "a" * 64}, "LMS course reference"),
    ({"lms_course_ref": "lms-course/" + "A" * 64}, "LMS course reference"),
    ({"lms_course_ref": "lms-course/" + "a" * 63}, "LMS course reference"),
])
def test_malformed_lms_node_facts_are_refused(session, overrides, message) -> None:
    repository = LibraryRepository(session)
    with pytest.raises(LibraryConflict, match=message):
        repository.import_academic_node(actor=MODERATOR, node=_node("course", "oph", **overrides))


def test_only_course_chapter_and_lesson_nodes_carry_an_lms_course(session) -> None:
    repository = LibraryRepository(session)
    with pytest.raises(LibraryConflict, match="carries an LMS course"):
        repository.import_academic_node(actor=MODERATOR, node=_node("program", "medicine", lms_course_ref=LMS_COURSE))
    with pytest.raises(LibraryConflict, match="kind is invalid"):
        repository.import_academic_node(actor=MODERATOR, node=_node("topic", "oph"))


def test_a_reimport_refreshes_order_and_change_facts_but_never_the_identity(session) -> None:
    repository = LibraryRepository(session)
    first = repository.import_academic_node(actor=MODERATOR, node=_node(
        "course", "oph", sort_order=1, source_digest=_digest("v1"),
    ))
    again = repository.import_academic_node(actor=MODERATOR, node=_node(
        "course", "oph", sort_order=2, source_digest=_digest("v2"), source_modified=datetime(2026, 10, 2, tzinfo=UTC),
    ))
    session.commit()
    assert again.id == first.id
    stored = session.get(RagLibraryNode, first.id)
    assert (stored.sort_order, stored.source_digest, stored.source_modified) == (2, _digest("v2"), datetime(2026, 10, 2))
    with pytest.raises(LibraryConflict, match="immutable"):
        repository.import_academic_node(actor=MODERATOR, node=_node("course", "oph", lms_course_ref=canonical_lms_course_ref("X")))
    # ``None`` is "not stated by this importer", never "clear it".
    kept = repository.import_academic_node(actor=MODERATOR, node=_node(
        "course", "oph", lms_course_ref=None, sort_order=None, source_digest=None, source_modified=None,
    ))
    session.commit()
    stored = session.get(RagLibraryNode, kept.id)
    assert (stored.lms_course_ref, stored.sort_order, stored.source_digest, stored.source_modified) == (
        LMS_COURSE, 2, _digest("v2"), datetime(2026, 10, 2),
    )


def test_a_snapshot_reimport_after_the_lms_bound_a_node_neither_fails_nor_erases_the_lms_facts(session) -> None:
    """``academic_snapshot`` builds nodes with no LMS field; re-running it is routine."""
    repository = LibraryRepository(session)
    rows = [{
        "program_id": "MBBCh", "program_title": "Medicine", "curriculum_row_id": "PC-1", "course_id": "OPH-101",
        "course_title": "Ophthalmology", "study_level": 4, "semester_ref": "S1",
        "chapter_id": "CH-1", "chapter_title": "Cornea", "parent_curriculum_row_id": "PC-1",
    }]
    snapshot = build_academic_nodes(rows)
    assert not snapshot.missing_parent_source_ids
    import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=snapshot.nodes)
    course = next(node for node in snapshot.nodes if node.kind == "course")
    assert (course.lms_course_ref, course.sort_order, course.source_modified, course.source_digest) == (None, None, None, None)
    # The LMS sync binds its facts to the node the snapshot created.
    bound = repository.import_academic_node(actor=MODERATOR, node=replace(
        course, lms_course_ref=LMS_COURSE, sort_order=7, source_digest=_digest("row"),
        source_modified=datetime(2026, 10, 3, 8, tzinfo=UTC),
    ))
    session.commit()
    # The routine re-run of the snapshot importer must succeed unchanged.
    assert import_academic_snapshot(repository=repository, actor=MODERATOR, nodes=build_academic_nodes(rows).nodes) == len(snapshot.nodes)
    session.commit()
    session.expire_all()
    stored = session.get(RagLibraryNode, bound.id)
    assert (stored.lms_course_ref, stored.sort_order, stored.source_digest, stored.source_modified) == (
        LMS_COURSE, 7, _digest("row"), datetime(2026, 10, 3, 8),
    )
    # A different LMS key is still refused: only ``None`` means "unchanged".
    with pytest.raises(LibraryConflict, match="immutable"):
        repository.import_academic_node(actor=MODERATOR, node=replace(course, lms_course_ref=canonical_lms_course_ref("X")))


def test_an_lms_course_key_can_be_bound_once_to_a_node_imported_before_it(session) -> None:
    repository = LibraryRepository(session)
    node = repository.import_academic_node(actor=MODERATOR, node=_node("course", "oph", lms_course_ref=None))
    repository.import_academic_node(actor=MODERATOR, node=_node("course", "oph"))
    session.commit()
    assert session.get(RagLibraryNode, node.id).lms_course_ref == LMS_COURSE


def test_an_lms_resource_is_public_and_one_per_source_key(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    created = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    session.commit()
    stored = session.get(RagLibraryResource, created.id)
    assert (stored.component, stored.lesson_ref, stored.lms_source_key) == ("notes", "oph/ch1/l1", "Course Lesson:L1:body")
    assert stored.source_digest == _digest("body")
    assert stored.source_modified == datetime(2026, 10, 1, 9, 30)
    # A re-sync of the same LMS field lands on the same resource, even after
    # its content and title changed: the change is a new version's business.
    again = repository.create_resource(actor=MODERATOR, draft=_lms_draft(title="Lecture 1 (rev)", source_digest=_digest("body2")))
    assert again.id == created.id
    assert session.scalar(select(RagLibraryResource.title).where(RagLibraryResource.id == created.id)) == "Lecture 1 notes"
    # The same key at another placement is a conflict, never a second resource.
    for overrides in (
        {"lesson_ref": "oph/ch1/l2"}, {"component": "slides"}, {"chapter_ref": "oph/ch2", "lesson_ref": "oph/ch2/l3"},
        {"course_ref": "course/oph"}, {"chapter_ref": "oph/ch1", "lesson_ref": None},
    ):
        with pytest.raises(LibraryConflict, match="different placement"):
            repository.create_resource(actor=MODERATOR, draft=_lms_draft(**overrides))
    assert session.scalar(select(text("COUNT(*)")).select_from(RagLibraryResource)) == 1


def test_an_lms_source_key_differing_only_by_letter_case_is_the_same_resource(session) -> None:
    """``utf8mb4_unicode_ci`` finds ``File:ABC`` for ``File:abc``; so does Frappe."""
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    created = repository.create_resource(actor=MODERATOR, draft=_lms_draft(lms_source_key="File:Lecture-ABC.pdf", component="slides"))
    again = repository.create_resource(actor=MODERATOR, draft=_lms_draft(lms_source_key="File:lecture-abc.PDF", component="slides"))
    assert again.id == created.id
    assert session.scalar(select(text("COUNT(*)")).select_from(RagLibraryResource)) == 1


@pytest.mark.parametrize("finalize", [False, True], ids=["deletion_pending", "deleted"])
def test_a_resync_of_a_withdrawn_lms_resource_is_refused_explicitly(session, finalize) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    repository.request_resource_deletion(actor=MODERATOR, resource_id=resource.id)
    if finalize:
        repository.finalize_resource_deletion(resource_id=resource.id)
    session.commit()
    assert session.get(RagLibraryResource, resource.id).publication_state == ("deleted" if finalize else "deletion_pending")
    with pytest.raises(LibraryConflict, match="LMS source was withdrawn"):
        repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    assert session.scalar(select(text("COUNT(*)")).select_from(RagLibraryResource)) == 1


@pytest.mark.parametrize("overrides, message", [
    ({"component": "video"}, "component"),
    ({"component": None}, "component"),
    ({"lms_source_key": None}, "source key"),
    ({"lms_source_key": "Course Lesson:L1:notes"}, "source key"),
    ({"lms_source_key": "File:L1 "}, "source key"),
    ({"lesson_ref": "  "}, "lesson reference"),
    ({"source_digest": "x" * 64}, "LMS source digest"),
    ({"source_modified": "yesterday"}, "LMS source timestamp"),
])
def test_malformed_lms_resource_facts_are_refused(session, overrides, message) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    with pytest.raises(LibraryConflict, match=message):
        repository.create_resource(actor=MODERATOR, draft=_lms_draft(**overrides))


@pytest.mark.parametrize("overrides, message", [
    ({"lesson_ref": "oph/ch1/missing"}, "not a lesson of the resource's chapter"),
    # A lesson of another chapter of the same course.
    ({"lesson_ref": "oph/ch2/l3"}, "not a lesson of the resource's chapter"),
    # A node that exists but is not a lesson.
    ({"lesson_ref": "oph/ch2"}, "not a lesson of the resource's chapter"),
    ({"chapter_ref": None}, "must name its chapter"),
    ({"course_ref": canonical_lms_course_ref("OTHER")}, "not a lesson of the resource's course"),
])
def test_a_resource_lesson_must_be_an_imported_lesson_of_its_own_chapter_and_course(session, overrides, message) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    with pytest.raises(LibraryConflict, match=message):
        repository.create_resource(actor=MODERATOR, draft=_lms_draft(**overrides))
    # The programme-scoped course key of the lesson is accepted like its LMS key.
    accepted = repository.create_resource(actor=MODERATOR, draft=_lms_draft(course_ref="course/oph"))
    assert accepted.lesson_ref == "oph/ch1/l1"


def _admin_lesson_draft(**extra) -> ResourceDraft:
    """A moderator's own upload into an LMS lesson: a lesson, none of the sync's mirrored fields."""
    fields = {
        "scope": "public", "course_ref": LMS_COURSE, "chapter_ref": "oph/ch1", "title": "Admin handout",
        "original_digest": _digest("handout"), "retention": "academic_ephemeral", "lesson_ref": "oph/ch1/l1",
    }
    fields.update(extra)
    return ResourceDraft(**fields)


def test_a_moderator_upload_carries_a_lesson_without_any_lms_source_fact(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    created = repository.create_resource(actor=MODERATOR, draft=_admin_lesson_draft())
    assert (created.lesson_ref, created.component, created.lms_source_key) == ("oph/ch1/l1", None, None)


@pytest.mark.parametrize("overrides, message", [
    ({"lesson_ref": "oph/ch1/missing"}, "not a lesson of the resource's chapter"),
    ({"lesson_ref": "oph/ch2/l3"}, "not a lesson of the resource's chapter"),
    ({"lesson_ref": "  "}, "lesson reference"),
    ({"chapter_ref": None}, "must name its chapter"),
    ({"course_ref": canonical_lms_course_ref("OTHER")}, "not a lesson of the resource's course"),
])
def test_a_moderator_upload_lesson_gets_the_same_placement_check(session, overrides, message) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    with pytest.raises(LibraryConflict, match=message):
        repository.create_resource(actor=MODERATOR, draft=_admin_lesson_draft(**overrides))


def test_a_private_upload_cannot_carry_lms_facts(session) -> None:
    repository = LibraryRepository(session)
    for overrides in ({"component": "notes"}, {"lesson_ref": "oph/ch1/l1"}, {"lms_source_key": "File:abc"},
                      {"source_digest": _digest("x")}):
        draft = ResourceDraft("private", "course/oph", None, "My notes", _digest("mine"), "private", **overrides)
        with pytest.raises(LibraryConflict, match="must be a public resource"):
            repository.create_resource(actor=STUDENT, draft=draft)
    # Without them it is the ordinary private upload it always was.
    plain = repository.create_resource(actor=STUDENT, draft=ResourceDraft("private", "course/oph", None, "My notes", _digest("mine"), "private"))
    assert (plain.component, plain.lesson_ref, plain.lms_source_key) == (None, None, None)


def test_a_version_job_queue_refuses_the_lms_sync_kind(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    version = repository.stage_source_version(
        actor=SYNC, resource_id=resource.id,
        draft=SourceVersionDraft("public/oph/l1/notes.txt", _digest("body"), "notes.txt", "text/plain"),
    )
    with pytest.raises(LibraryConflict, match="job policy"):
        repository.enqueue_job(actor=MODERATOR, resource_id=resource.id, version_id=version.id, kind="lms_sync")


def test_a_claimed_lms_index_job_carries_its_placement_and_display_titles(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository)
    repository.import_academic_node(actor=MODERATOR, node=_node("lesson", "oph/ch1/l1", parent="oph/ch1", title="Cornea"))
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    version = repository.stage_source_version(
        actor=SYNC, resource_id=resource.id,
        draft=SourceVersionDraft("public/oph/l1/notes.txt", _digest("body"), "notes.txt", "text/plain"),
        index_profile="hybrid-v1",
    )
    job = repository.accept_index_job(actor=MODERATOR, resource_id=resource.id, version_id=version.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None and claim.id == job.id
    context = repository.get_claimed_index_context(job_id=job.id, lease_fence=claim.lease_fence)
    assert (context.lesson_ref, context.component) == ("oph/ch1/l1", "notes")
    assert context.extraction_policy == "lms_tolerant"
    # The course title is found through the LMS course key the resource is bound to.
    assert (context.resource_title, context.lesson_title, context.course_title) == ("Lecture 1 notes", "Cornea", "Ophthalmology")


def test_only_the_lms_sync_stages_a_version_of_an_lms_resource(session) -> None:
    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    with pytest.raises(LibraryConflict, match="LMS sync only"):
        repository.stage_source_version(
            actor=MODERATOR, resource_id=resource.id,
            draft=SourceVersionDraft("public/oph/l1/notes.txt", _digest("body"), "notes.txt", "text/plain"),
        )


def test_a_claimed_upload_index_job_has_no_lms_placement(session) -> None:
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=STUDENT, draft=ResourceDraft("private", "course/oph", None, "My notes", _digest("mine"), "private"),
    )
    version = repository.stage_source_version(
        actor=STUDENT, resource_id=resource.id,
        draft=SourceVersionDraft("private/s/x/mine.txt", _digest("mine"), "mine.txt", "text/plain"),
    )
    job = repository.accept_index_job(actor=STUDENT, resource_id=resource.id, version_id=version.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None
    context = repository.get_claimed_index_context(job_id=job.id, lease_fence=claim.lease_fence)
    assert (context.lesson_ref, context.component, context.lesson_title, context.course_title) == (None, None, None, None)
    # A private upload's title (usually its file name) never reaches Qdrant.
    assert context.resource_title is None


def test_lms_inventory_does_not_fetch_version_content_for_normal_state(session):
    from sqlalchemy import event

    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    repository.stage_source_version(actor=SYNC, resource_id=resource.id,
        draft=SourceVersionDraft("public/oph/l1/notes.txt", _digest("body"), "notes.txt", "text/plain"))
    session.flush()
    statements = []
    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement.lower())
    event.listen(session.bind, "before_cursor_execute", capture)
    try:
        assert len(repository.list_lms_resources(actor=MODERATOR)) == 1
    finally:
        event.remove(session.bind, "before_cursor_execute", capture)
    assert not any("extracted_text" in sql or "extraction_manifest" in sql for sql in statements)


def test_lms_inventory_counts_history_without_loading_history_rows(session):
    from sqlalchemy import event

    repository = LibraryRepository(session)
    _tree(repository, lessons=True)
    resource = repository.create_resource(actor=MODERATOR, draft=_lms_draft())
    for index in range(30):
        repository.stage_source_version(actor=SYNC, resource_id=resource.id,
            draft=SourceVersionDraft(f"public/oph/l1/{index}.txt", _digest("body"), "notes.txt", "text/plain"))
    session.flush()
    statements = []
    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql = statement.lower()
        if "from rag_library_versions" in sql:
            statements.append(sql)
    event.listen(session.bind, "before_cursor_execute", capture)
    try:
        states = repository.list_lms_resources(actor=MODERATOR)
    finally:
        event.remove(session.bind, "before_cursor_execute", capture)
    assert states[0].latest_original_streak == 30
    assert all("limit" in sql or "count(" in sql for sql in statements)
