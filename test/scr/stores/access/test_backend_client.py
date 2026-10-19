from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from scr.stores.access.backend_client import StudentAccessContext


def test_student_access_context_keeps_its_role_verbatim_and_identity_is_immutable() -> None:
    administrator = StudentAccessContext(
        user_id="administrator@example.invalid",
        role="admin",
        course_offering_ids=("course-a",),
    )
    student = StudentAccessContext(
        user_id="student@example.invalid",
        role="student",
        course_offering_ids=("course-a",),
    )
    near_match = StudentAccessContext(
        user_id="operator@example.invalid",
        role="administrator",
        course_offering_ids=(),
    )

    # ``is_admin`` (no caller) was removed on 2026-10-11; the role is stored
    # exactly as resolved, with no normalisation of a near match.
    assert (administrator.role, student.role, near_match.role) == ("admin", "student", "administrator")
    with pytest.raises(FrozenInstanceError):
        student.role = "admin"  # type: ignore[misc]
