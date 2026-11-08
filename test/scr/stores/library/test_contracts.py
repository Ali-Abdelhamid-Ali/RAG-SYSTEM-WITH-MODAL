"""``scr/stores/library/contracts.py``: the trusted value contracts of the library core.

Mirror of the contracts module (``test/inventory/non_rag_inventory.py``'s 1:1
rule).  The dataclasses are exercised by every library test; this file pins the
module's own behaviour: actor authority, the opaque course key and the
relative-storage-path fence.
"""
from __future__ import annotations

from hashlib import sha256
from urllib.parse import quote

import pytest

from scr.library_errors import LibraryConflict as LeafConflict
from scr.stores.library.contracts import (
    ACADEMIC_NODE_KINDS,
    LIBRARY_JOB_KINDS,
    LMS_RESOURCE_COMPONENTS,
    LMS_SYNC_JOB_KIND,
    VERSION_JOB_KINDS,
    LibraryActor,
    LibraryConflict,
    canonical_course_ref,
    canonical_lms_course_ref,
    is_lms_source_key,
    validate_relative_original_path,
)


def _actor(*roles: str, courses: tuple[str, ...] = ("course/a",)) -> LibraryActor:
    return LibraryActor(owner_user_id="student@example.invalid", roles=frozenset(roles), allowed_course_refs=frozenset(courses))


def test_only_the_moderator_role_carries_publication_authority() -> None:
    assert _actor("moderator").is_moderator() is True
    for role in ("Moderator", "administrator", "System Manager", "moderator "):
        assert _actor(role).is_moderator() is False, role
    assert _actor().is_moderator() is False


def test_course_permission_is_exact_membership_in_the_verified_grants() -> None:
    actor = _actor(courses=("course/a", "course/b"))
    assert actor.permits_course("course/a") and actor.permits_course("course/b")
    for other in ("course/c", "course/A", "course/a ", "", "course/"):
        assert actor.permits_course(other) is False, other
    # A moderator role does not widen course grants.
    assert _actor("moderator", courses=()).permits_course("course/a") is False


def test_actor_is_frozen() -> None:
    actor = _actor()
    with pytest.raises(AttributeError):
        actor.owner_user_id = "someone-else"  # type: ignore[misc]


def test_course_ref_is_a_stable_opaque_digest_of_encoded_components() -> None:
    ref = canonical_course_ref("طب بشري", 3, "fall", "OPH-301")
    encoded = "\x1f".join((quote("طب بشري", safe=""), "3", quote("fall", safe=""), quote("OPH-301", safe="")))
    assert ref == "course/" + sha256(encoded.encode("utf-8")).hexdigest()
    assert ref == canonical_course_ref("طب بشري", 3, "fall", "OPH-301")
    assert len(ref) == len("course/") + 64
    # Each component is encoded before joining, so a separator inside a field
    # cannot make two different courses collide.
    assert canonical_course_ref("a/b", 1, "s", "c") != canonical_course_ref("a", 1, "b/s", "c")
    assert canonical_course_ref("p", 1, "s", "c") != canonical_course_ref("p", 2, "s", "c")
    # Long program names still produce a bounded grant key.
    assert len(canonical_course_ref("ب" * 255, 0, "s", "c")) == len(ref)


@pytest.mark.parametrize("study_level", [-1, 21, True, 1.0, "1"])
def test_course_ref_rejects_an_out_of_range_or_non_integer_study_level(study_level) -> None:
    with pytest.raises(LibraryConflict, match="study level"):
        canonical_course_ref("p", study_level, "s", "c")  # type: ignore[arg-type]


@pytest.mark.parametrize("program, semester, course", [
    ("", "s", "c"),
    ("   ", "s", "c"),
    ("p", "s\n", "c"),
    ("p", "s", "x" * 256),
    ("p", "s", None),
])
def test_course_ref_rejects_blank_control_oversized_or_non_string_components(program, semester, course) -> None:
    with pytest.raises(LibraryConflict, match="course reference component"):
        canonical_course_ref(program, 1, semester, course)  # type: ignore[arg-type]


@pytest.mark.parametrize("value, normalized", [
    ("private/u1/abc.pdf", "private/u1/abc.pdf"),
    ("a//b", "a/b"),
    ("a/./b", "a/b"),
    ("file.pdf", "file.pdf"),
])
def test_relative_original_path_is_normalized(value: str, normalized: str) -> None:
    assert validate_relative_original_path(value) == normalized


@pytest.mark.parametrize("value, message", [
    ("/etc/passwd", "escapes"),
    ("../outside.pdf", "escapes"),
    ("a/../../b", "escapes"),
    (".", "escapes"),
    ("", "invalid"),
    ("x" * 513, "invalid"),
    (None, "invalid"),
])
def test_relative_original_path_refuses_host_paths_and_traversal(value, message: str) -> None:
    with pytest.raises(LibraryConflict, match=message):
        validate_relative_original_path(value)  # type: ignore[arg-type]


def test_the_failure_type_is_the_platform_leaf_class() -> None:
    assert LibraryConflict is LeafConflict


# --- M13 (T8): LMS keys and vocabularies -------------------------------------


def test_the_lms_course_key_is_one_opaque_key_per_lms_course() -> None:
    key = canonical_lms_course_ref("Ophthalmology 101")
    assert key == "lms-course/" + sha256(quote("Ophthalmology 101", safe="").encode("utf-8")).hexdigest()
    assert canonical_lms_course_ref("Ophthalmology 101") == key
    assert canonical_lms_course_ref("Ophthalmology 102") != key
    # Its own prefix: it can never equal a programme-scoped course key.
    assert not key.startswith("course/") and len(key) <= 255


@pytest.mark.parametrize("invalid", ["", "   ", "a" * 256, "bad\nname", None, 7])
def test_the_lms_course_key_refuses_a_blank_control_oversized_or_non_string_name(invalid) -> None:
    with pytest.raises(LibraryConflict, match="LMS course reference"):
        canonical_lms_course_ref(invalid)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [
    "Course Lesson:abc123:body", "Course Lesson:درس 1:body", "File:f1a2b3", "File:Lecture 1.pdf",
])
def test_an_lms_source_key_names_a_lesson_body_or_a_file(value: str) -> None:
    assert is_lms_source_key(value) is True


@pytest.mark.parametrize("value", [
    None, "", "File:", "Course Lesson::body", "Course Lesson:x", "Course Lesson:x:notes", "Lesson:x:body",
    "File:x ", "File: x", "File:a\nb", "File:a\x7fb", "File:" + "a" * 251, 5,
])
def test_anything_else_is_not_an_lms_source_key(value) -> None:
    assert is_lms_source_key(value) is False


def test_the_lms_vocabularies_are_closed() -> None:
    assert ACADEMIC_NODE_KINDS == {"program", "year", "semester", "course", "chapter", "lesson"}
    assert LMS_RESOURCE_COMPONENTS == {"notes", "slides", "document", "video_transcript"}
    assert VERSION_JOB_KINDS == {"index", "reindex", "cleanup"}
    assert LMS_SYNC_JOB_KIND == "lms_sync"
    assert LIBRARY_JOB_KINDS == VERSION_JOB_KINDS | {LMS_SYNC_JOB_KIND}
    # Every component fits ``rag_library_resources.component`` (VARCHAR(24)).
    assert max(len(value) for value in LMS_RESOURCE_COMPONENTS) <= 24


# B4 (release 2026-11-08): a conflict names why, and the worker stores it.

def test_a_conflict_carries_a_closed_code_and_defaults_to_library_contract():
    import re
    from pathlib import Path
    from scr.stores.library.contracts import LIBRARY_CONFLICT_CODES, LibraryConflict, library_failure_code

    assert LibraryConflict("x").code == "library_contract"
    assert LibraryConflict("x", code="no_indexable_text").code == "no_indexable_text"
    with pytest.raises(ValueError):
        LibraryConflict("x", code="Not A Code")
    assert library_failure_code(LibraryConflict("x", code="document_too_large")) == "document_too_large"
    # An unknown (shape-valid) code never reaches the durable column.
    assert library_failure_code(LibraryConflict("x", code="not_in_vocabulary")) == "library_contract"
    assert library_failure_code(ValueError("x")) == "library_contract"
    # Every code a library module names is in the vocabulary, and fits ``failure_code`` (64).
    root = Path(__file__).resolve().parents[4] / "scr"
    named = set()
    for path in [*root.joinpath("stores", "library").glob("*.py"), root / "integrations" / "library_api.py"]:
        named |= set(re.findall(r'code="([a-z_]+)"', path.read_text(encoding="utf-8")))
    conflict_codes = {code for code in named if code in LIBRARY_CONFLICT_CODES}
    assert {"no_indexable_text", "search_selection_too_large", "job_lease_stale"} <= conflict_codes
    assert all(len(code) <= 48 for code in LIBRARY_CONFLICT_CODES)


def test_the_inbox_maps_actionable_index_codes_to_student_reasons():
    from scr.integrations.frappe_rest.inbox import FILE_REFUSAL_REASONS
    from scr.integrations.frappe_rest.inbox_runtime import _STATE_REASONS
    from scr.stores.library.contracts import LIBRARY_CONFLICT_CODES

    assert set(_STATE_REASONS.values()) <= set(FILE_REFUSAL_REASONS)
    assert {"no_indexable_text", "document_unsupported", "document_too_large"} <= set(_STATE_REASONS) & LIBRARY_CONFLICT_CODES
