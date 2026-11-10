"""Synthetic load-test students: only the reserved domain, only when switched on."""
from __future__ import annotations

import pytest

from scr.integrations.load_test_identity import LoadTestIdentity, LoadTestIdentitySettings, is_load_test_owner

SYNTHETIC = "s0001@load-test.invalid"
REAL = "student@motc.albasarcamp.org"


class Real:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def fetch(self, owner_user_id):
        self.calls.append(f"fetch:{owner_user_id}")
        return "real"

    def fetch_fresh(self, owner_user_id):
        self.calls.append(f"fresh:{owner_user_id}")
        return "real"

    def authorize_lms_lessons(self, *, owner_user_id, course, lessons):
        self.calls.append(f"lessons:{owner_user_id}")
        return frozenset()


def test_only_the_reserved_domain_is_synthetic() -> None:
    assert is_load_test_owner(SYNTHETIC)
    assert not is_load_test_owner(REAL)
    assert not is_load_test_owner("@load-test.invalid")
    assert not is_load_test_owner("x@load-test.invalid.example.org")
    assert not is_load_test_owner(None)


def test_off_by_default_every_owner_goes_to_the_real_client() -> None:
    real = Real()
    identity = LoadTestIdentity(real, LoadTestIdentitySettings.from_environment({}))
    assert identity.fetch_fresh(SYNTHETIC) == "real"
    assert real.calls == [f"fresh:{SYNTHETIC}"]


def test_switched_on_synthetic_owners_take_only_the_named_courses() -> None:
    real = Real()
    settings = LoadTestIdentitySettings.from_environment(
        {"RAVEN_LOAD_TEST_ACTORS_ENABLED": "true", "RAVEN_LOAD_TEST_COURSES": "refraction, anatomy"},
    )
    identity = LoadTestIdentity(real, settings)
    evidence = identity.fetch_fresh(SYNTHETIC)
    assert evidence.enabled and evidence.lms_course_ids == {"refraction", "anatomy"}
    assert identity.authorize_lms_lessons(owner_user_id=SYNTHETIC, course="anatomy", lessons=("l1",)) == {"l1"}
    assert identity.authorize_lms_lessons(owner_user_id=SYNTHETIC, course="other", lessons=("l1",)) == frozenset()
    assert identity.fetch(REAL) == "real"
    assert real.calls == [f"fetch:{REAL}"]


def test_switching_on_without_courses_is_refused() -> None:
    with pytest.raises(ValueError):
        LoadTestIdentitySettings.from_environment({"RAVEN_LOAD_TEST_ACTORS_ENABLED": "true"})
    with pytest.raises(ValueError):
        LoadTestIdentitySettings.from_environment({"RAVEN_LOAD_TEST_ACTORS_ENABLED": "yes"})
