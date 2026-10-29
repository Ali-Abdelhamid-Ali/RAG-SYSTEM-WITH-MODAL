"""``FrappeRestStudentDirectory``: user + LMS Enrollment facts, TTL cache, lesson ACL."""

from __future__ import annotations

import pytest

from scr.integrations.frappe_rest.identity import (
    FrappeRestStudentDirectory,
    FrappeStudentFacts,
    StudentDirectoryDenied,
    StudentDirectoryUnavailable,
    TtlCache,
)
from test.scr.integrations.frappe_rest._fake_frappe import SERVICE_KEY, STUDENT, FakeFrappe


def _seed(fake: FakeFrappe) -> None:
    fake.put("User", {"name": STUDENT, "enabled": 1, "roles": [{"role": "LMS Student"}, {"role": "Student"}]})
    fake.put("LMS Enrollment", {"name": "e1", "member": STUDENT, "course": "anatomy", "progress": 20})
    fake.put("LMS Enrollment", {"name": "e2", "member": STUDENT, "course": "physiology", "progress": 0})
    fake.put("LMS Enrollment", {"name": "e3", "member": "x@example.invalid", "course": "pharmacology", "progress": 0})
    fake.put("LMS Course", {"name": "anatomy", "title": "Anatomy", "published": 1})
    fake.put("LMS Course", {"name": "physiology", "title": "Physiology", "published": 0})
    for name, course in (("l1", "anatomy"), ("l2", "anatomy"), ("l9", "physiology")):
        fake.put("Course Lesson", {"name": name, "course": course, "chapter": "ch"})


def _directory(fake: FakeFrappe, now: list[float] | None = None, **overrides) -> FrappeRestStudentDirectory:
    clock = (lambda: now[0]) if now is not None else (lambda: 0.0)
    return FrappeRestStudentDirectory(fake.client(**overrides), clock=clock)


def test_facts_come_from_the_user_and_its_lms_enrolments_with_the_service_account() -> None:
    fake = FakeFrappe()
    _seed(fake)
    facts = _directory(fake).fetch_fresh(STUDENT)
    assert facts == FrappeStudentFacts(
        user_id=STUDENT,
        enabled=True,
        roles=frozenset({"LMS Student", "Student"}),
        lms_course_ids=frozenset({"anatomy", "physiology"}),
    )
    assert {r.headers["authorization"] for r in fake.requests} == {SERVICE_KEY.authorization()}


def test_fetch_is_cached_for_its_ttl_and_fetch_fresh_never_is() -> None:
    fake = FakeFrappe()
    _seed(fake)
    now = [100.0]
    directory = _directory(fake, now, identity_cache_seconds=60.0)
    directory.fetch(STUDENT)
    reads = len(fake.requests)
    directory.fetch(STUDENT)
    assert len(fake.requests) == reads
    directory.fetch_fresh(STUDENT)
    assert len(fake.requests) == 2 * reads
    now[0] = 161.0
    directory.fetch(STUDENT)
    assert len(fake.requests) == 3 * reads


def test_a_denial_is_never_cached_and_maps_to_denied() -> None:
    fake = FakeFrappe()
    directory = _directory(fake, identity_cache_seconds=60.0)
    for _ in range(2):
        with pytest.raises(StudentDirectoryDenied):
            directory.fetch(STUDENT)  # no User document: 404
    assert len(fake.requests) == 2


def test_an_outage_or_an_invalid_answer_is_unavailable() -> None:
    fake = FakeFrappe()
    _seed(fake)
    fake.failures.append(503)
    with pytest.raises(StudentDirectoryUnavailable):
        _directory(fake, max_retries=0).fetch(STUDENT)
    fake.documents["User"][STUDENT]["roles"] = "Student"
    with pytest.raises(StudentDirectoryUnavailable):
        _directory(fake).fetch(STUDENT)


def test_lessons_are_granted_only_inside_a_published_enrolled_course() -> None:
    fake = FakeFrappe()
    _seed(fake)
    directory = _directory(fake)
    assert directory.authorize_lms_lessons(owner_user_id=STUDENT, course="anatomy", lessons=("l1", "l2", "l9")) == {"l1", "l2"}
    assert directory.authorize_lms_lessons(owner_user_id=STUDENT, course="physiology", lessons=("l9",)) == frozenset()
    assert directory.authorize_lms_lessons(owner_user_id=STUDENT, course="pharmacology", lessons=("l1",)) == frozenset()


@pytest.mark.parametrize("lessons", [(), ("b", "a"), ("a", "a"), tuple(f"l{i:03d}" for i in range(101))])
def test_an_invalid_lesson_request_is_refused_before_any_read(lessons: tuple[str, ...]) -> None:
    fake = FakeFrappe()
    with pytest.raises(StudentDirectoryUnavailable):
        _directory(fake).authorize_lms_lessons(owner_user_id=STUDENT, course="anatomy", lessons=lessons)
    assert fake.requests == []


def test_the_ttl_cache_is_bounded_and_zero_ttl_disables_it() -> None:
    cache: TtlCache[str, int] = TtlCache(ttl_seconds=10, max_entries=2, clock=lambda: 0.0)
    for key, value in (("a", 1), ("b", 2), ("c", 3)):
        cache.put(key, value)
    assert (cache.get("a"), cache.get("b"), cache.get("c")) == (None, 2, 3)
    off: TtlCache[str, int] = TtlCache(ttl_seconds=0, max_entries=2)
    off.put("a", 1)
    assert off.get("a") is None
