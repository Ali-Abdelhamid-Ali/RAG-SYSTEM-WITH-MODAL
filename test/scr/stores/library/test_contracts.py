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
    LibraryActor,
    LibraryConflict,
    canonical_course_ref,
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
