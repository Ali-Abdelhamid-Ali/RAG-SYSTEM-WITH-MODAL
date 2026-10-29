"""LMS enrolments grant library courses, on the migrated MariaDB head (M13, T5).

``RavenLibraryIdentityResolver`` builds a student's ``allowed_course_refs`` as
the union of (1) the programme courses (``Program Enrollment`` -> course
nodes), (2) the ``lms_course_ref`` those programme course nodes are linked
to, and (3) ``canonical_lms_course_ref(name)`` for every ``LMS Enrollment``
course whose canonical node exists (decision ق-W: ``kind='course'``,
``source_system='lms'``, ``source_id`` the LMS Course name, ``course_ref ==
lms_course_ref``).  The unit tests with a fake session are in
``test_library_access.py``; this file runs the real SQL against the real
schema, and drives the real identity client through ``httpx.MockTransport``
so the positive-only cache is exercised too.  It is separate from
``test_library_access.py`` because that file's autouse guard replaces
``httpx.Client.send``, which ``MockTransport`` is reached through.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from scr.DB.models.rag_library import RagLibraryNode
from scr.integrations.library_access import (
    LIBRARY_IDENTITY_METHOD_PATH,
    LibraryIdentityDenied,
    LibraryIdentityUnavailable,
    RavenLibraryIdentityClient,
    RavenLibraryIdentityResolver,
    RavenLibraryIdentitySettings,
)
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.library.contracts import canonical_course_ref, canonical_lms_course_ref

pytestmark = pytest.mark.non_rag_mariadb

_OWNER = "synthetic.student@example.invalid"
_SITE = "raven.localhost"
_URL = f"https://raven.example.invalid{LIBRARY_IDENTITY_METHOD_PATH}"
_PROGRAM = "طب الأسنان السريري المتقدم"
_SEMESTER = "term 1"
_EDU_COURSE = "ANAT-101"
_EDU_REF = canonical_course_ref(_PROGRAM, 2, _SEMESTER, _EDU_COURSE)
_LMS_COURSE = "OPH-101"
_LMS_REF = canonical_lms_course_ref(_LMS_COURSE)
_LINKED_LMS_COURSE = "ANAT-LMS"
_LINKED_LMS_REF = canonical_lms_course_ref(_LINKED_LMS_COURSE)
_UNIMPORTED_LMS_COURSE = "NOT-IMPORTED-101"
_UNIMPORTED_EDU_COURSE = "PHYSIO-202"


def _signed_settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-api.localhost",
        keys=(
            ServiceKey(
                key_id="native-read-a",
                purpose=ServicePurpose.NATIVE_READ,
                site=_SITE,
                secret=b"n" * 32,
            ),
        ),
        replay_redis_url="redis://localhost:6379/9",
        allow_insecure_same_host_http=True,
    )


class _Bridge:
    """The bridge's ``library_identity`` answer, which a test may change."""

    def __init__(self, **body: Any) -> None:
        self.body: dict[str, Any] = {
            "lms_access_contract": "lms-access-v1",
            "owner_user_id": _OWNER,
            "enabled": True,
            "has_student_record": True,
            "roles": ["Student"],
            "program": None,
            "course_source_ids": [],
            **body,
        }
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return httpx.Response(200, json={"message": self.body})


@pytest.fixture
def engine(migrated_native_schema):
    with Session(migrated_native_schema) as session:
        session.add_all(
            [
                # An Education/programme course node, linked to an LMS Course.
                RagLibraryNode(
                    source_system="motc",
                    source_id=f"{_PROGRAM}:{_EDU_COURSE}",
                    source_context=_PROGRAM,
                    local_alias="t5/edu/anat",
                    kind="course",
                    title="Anatomy",
                    course_ref=_EDU_REF,
                    course_source_id=_EDU_COURSE,
                    study_level=2,
                    semester_ref=_SEMESTER,
                    lms_course_ref=_LINKED_LMS_REF,
                ),
                # The canonical nodes of two LMS Courses (ق-W).
                RagLibraryNode(
                    source_system="lms",
                    source_id=_LINKED_LMS_COURSE,
                    local_alias="t5/lms/anat",
                    kind="course",
                    title="Anatomy (LMS)",
                    course_ref=_LINKED_LMS_REF,
                    lms_course_ref=_LINKED_LMS_REF,
                ),
                RagLibraryNode(
                    source_system="lms",
                    source_id=_LMS_COURSE,
                    local_alias="t5/lms/oph",
                    kind="course",
                    title="Ophthalmology",
                    course_ref=_LMS_REF,
                    lms_course_ref=_LMS_REF,
                ),
            ]
        )
        session.commit()
    return migrated_native_schema


def _resolver(engine, bridge: _Bridge, *, cache_seconds: float = 0.0) -> RavenLibraryIdentityResolver:
    client = RavenLibraryIdentityClient(
        RavenLibraryIdentitySettings(
            identity_url=_URL,
            site=_SITE,
            service_auth_settings=_signed_settings(),
            cache_seconds=cache_seconds,
        ),
        client=httpx.Client(transport=httpx.MockTransport(bridge), follow_redirects=False),
    )
    return RavenLibraryIdentityResolver(lambda: Session(engine), identity_client=client)


def _refs(engine, bridge: _Bridge) -> frozenset[str]:
    return _resolver(engine, bridge).resolve(owner_user_id=_OWNER).allowed_course_refs


def test_programme_only_student_gets_the_programme_course_and_its_linked_lms_course(engine) -> None:
    bridge = _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE])

    assert _refs(engine, bridge) == frozenset({_EDU_REF, _LINKED_LMS_REF})


def test_lms_only_student_gets_the_canonical_lms_course(engine) -> None:
    bridge = _Bridge(lms_course_ids=[_LMS_COURSE])

    assert _refs(engine, bridge) == frozenset({_LMS_REF})


def test_programme_and_lms_enrolments_are_a_union(engine) -> None:
    bridge = _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE], lms_course_ids=[_LMS_COURSE])

    assert _refs(engine, bridge) == frozenset({_EDU_REF, _LINKED_LMS_REF, _LMS_REF})


def test_a_link_and_an_enrolment_to_the_same_lms_course_grant_its_one_canonical_ref(engine) -> None:
    """Both sources name the same canonical node; the de-duplicated picker list is T15's."""

    bridge = _Bridge(
        program=_PROGRAM, course_source_ids=[_EDU_COURSE], lms_course_ids=[_LINKED_LMS_COURSE]
    )

    assert _refs(engine, bridge) == frozenset({_EDU_REF, _LINKED_LMS_REF})


def test_a_linked_lms_reference_without_its_canonical_node_grants_only_the_programme_course(
    engine,
) -> None:
    """The link on the Education node is a candidate, not a grant (ق-W)."""

    with Session(engine) as session:
        session.query(RagLibraryNode).filter_by(local_alias="t5/lms/anat").delete()
        session.commit()

    assert _refs(engine, _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE])) == frozenset(
        {_EDU_REF}
    )


def test_a_linked_lms_node_that_breaks_the_canonical_rule_fails_closed(engine) -> None:
    with Session(engine) as session:
        node = session.query(RagLibraryNode).filter_by(local_alias="t5/lms/anat").one()
        node.source_id = "SOMETHING-ELSE"
        session.commit()

    with pytest.raises(LibraryIdentityUnavailable):
        _refs(engine, _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE]))


def test_an_lms_course_without_a_node_is_ignored_not_denied(engine) -> None:
    bridge = _Bridge(lms_course_ids=[_LMS_COURSE, _UNIMPORTED_LMS_COURSE])

    assert _refs(engine, bridge) == frozenset({_LMS_REF})


def test_only_unimported_lms_courses_and_no_programme_is_denied(engine) -> None:
    with pytest.raises(LibraryIdentityDenied, match="course access"):
        _refs(engine, _Bridge(lms_course_ids=[_UNIMPORTED_LMS_COURSE]))


def test_t17_student_b_with_an_unimported_programme_course_sees_the_lms_course(engine) -> None:
    """F1 (T17 §9-a): student B's programme course has no node; the LMS enrolment still grants.

    Before F1 the unimported programme course denied the whole identity, LMS
    courses included, so B was told no course was available.
    """

    bridge = _Bridge(
        program=_PROGRAM, course_source_ids=[_UNIMPORTED_EDU_COURSE], lms_course_ids=[_LMS_COURSE]
    )

    assert _refs(engine, bridge) == frozenset({_LMS_REF})


def test_an_unimported_programme_course_beside_an_imported_one_is_skipped(engine) -> None:
    bridge = _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE, _UNIMPORTED_EDU_COURSE])

    assert _refs(engine, bridge) == frozenset({_EDU_REF, _LINKED_LMS_REF})


def test_only_unimported_programme_courses_and_no_lms_enrolment_is_still_denied(engine) -> None:
    with pytest.raises(LibraryIdentityDenied, match="course access"):
        _refs(engine, _Bridge(program=_PROGRAM, course_source_ids=[_UNIMPORTED_EDU_COURSE]))


def test_a_programme_course_imported_under_another_programme_grants_nothing_here(engine) -> None:
    """Skipping never widens: the node must match the student's own programme."""

    bridge = _Bridge(
        program="برنامج آخر", course_source_ids=[_EDU_COURSE], lms_course_ids=[_LMS_COURSE]
    )

    assert _refs(engine, bridge) == frozenset({_LMS_REF})


def test_a_broken_programme_course_node_still_fails_closed_beside_an_lms_enrolment(engine) -> None:
    """A node that breaks the canonical rule is broken, not missing: never skipped."""

    with Session(engine) as session:
        node = session.query(RagLibraryNode).filter_by(local_alias="t5/edu/anat").one()
        node.study_level = 3
        session.commit()

    with pytest.raises(LibraryIdentityUnavailable):
        _refs(
            engine,
            _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE], lms_course_ids=[_LMS_COURSE]),
        )


def test_a_programme_course_node_is_never_an_lms_grant(engine) -> None:
    """``source_system='lms'`` is required: an Education node linked to the ref does not count.

    ``ANAT-LMS`` is reached here only as an LMS enrolment; with its canonical
    node removed, the Education node that carries the same ``lms_course_ref``
    must not stand in for it.
    """

    with Session(engine) as session:
        session.query(RagLibraryNode).filter_by(local_alias="t5/lms/anat").delete()
        session.commit()

    with pytest.raises(LibraryIdentityDenied, match="course access"):
        _refs(engine, _Bridge(lms_course_ids=[_LINKED_LMS_COURSE]))


def test_a_bridge_older_than_t5_keeps_today_s_programme_access(engine) -> None:
    bridge = _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE])
    assert "lms_course_ids" not in bridge.body

    assert _refs(engine, bridge) == frozenset({_EDU_REF, _LINKED_LMS_REF})


def test_a_student_with_no_enrolment_of_either_kind_is_denied(engine) -> None:
    with pytest.raises(LibraryIdentityDenied, match="enrollment"):
        _refs(engine, _Bridge(lms_course_ids=[]))


@pytest.mark.parametrize("value", [None, "OPH-101", [" OPH-101"], ["OPH-101", "OPH-101"], [7]])
def test_a_malformed_lms_course_ids_value_fails_closed(engine, value: object) -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _refs(engine, _Bridge(lms_course_ids=value))


def test_an_lms_node_that_breaks_the_canonical_rule_fails_closed(engine) -> None:
    with Session(engine) as session:
        node = session.query(RagLibraryNode).filter_by(local_alias="t5/lms/oph").one()
        node.course_ref = "course/" + "0" * 64
        session.commit()

    with pytest.raises(LibraryIdentityUnavailable):
        _refs(engine, _Bridge(lms_course_ids=[_LMS_COURSE]))


def test_an_lms_unenrolment_removes_the_course_once_the_cache_expires(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr("scr.integrations.library_access.monotonic", lambda: now[0])
    bridge = _Bridge(program=_PROGRAM, course_source_ids=[_EDU_COURSE], lms_course_ids=[_LMS_COURSE])
    resolver = _resolver(engine, bridge, cache_seconds=30.0)

    assert resolver.resolve(owner_user_id=_OWNER).allowed_course_refs == frozenset(
        {_EDU_REF, _LINKED_LMS_REF, _LMS_REF}
    )

    bridge.body["lms_course_ids"] = []
    # Within the TTL the positive answer is served from the cache.
    assert _LMS_REF in resolver.resolve(owner_user_id=_OWNER).allowed_course_refs
    assert bridge.calls == 1

    now[0] += 31.0
    assert resolver.resolve(owner_user_id=_OWNER).allowed_course_refs == frozenset(
        {_EDU_REF, _LINKED_LMS_REF}
    )
    assert bridge.calls == 2


def test_an_lms_only_student_who_unenrols_is_denied_once_the_cache_expires(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr("scr.integrations.library_access.monotonic", lambda: now[0])
    bridge = _Bridge(lms_course_ids=[_LMS_COURSE])
    resolver = _resolver(engine, bridge, cache_seconds=30.0)

    assert resolver.resolve(owner_user_id=_OWNER).allowed_course_refs == frozenset({_LMS_REF})

    bridge.body["lms_course_ids"] = []
    now[0] += 31.0
    with pytest.raises(LibraryIdentityDenied, match="enrollment"):
        resolver.resolve(owner_user_id=_OWNER)
    # The client caches a well-shaped *evidence* answer, and an evidence
    # answer with no enrolment is well shaped: the denial is the resolver's,
    # made afresh on every call from the cached evidence.  So re-enrolling is
    # seen once that entry expires too (unchanged by T5; the bound is the TTL).
    bridge.body["lms_course_ids"] = [_LMS_COURSE]
    now[0] += 31.0
    assert resolver.resolve(owner_user_id=_OWNER).allowed_course_refs == frozenset({_LMS_REF})
