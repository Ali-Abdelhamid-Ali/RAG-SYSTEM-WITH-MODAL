from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from scr.stores.access.backend_client import StudentAccessContext


def test_student_access_context_admin_boundary_is_exact_and_identity_is_immutable() -> None:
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

    assert administrator.is_admin is True
    assert student.is_admin is False
    assert near_match.is_admin is False
    with pytest.raises(FrozenInstanceError):
        student.role = "admin"  # type: ignore[misc]
