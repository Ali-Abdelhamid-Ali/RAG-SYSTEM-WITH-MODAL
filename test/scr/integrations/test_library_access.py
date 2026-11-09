"""Library identity now comes from Raven, never from the university database.

This file drives ``RavenLibraryIdentityResolver`` with an *injected* identity
client, so nothing here opens a socket and nothing here reads a ``tab*``
table.  The HTTP contract itself (signing, status mapping, caching, response
shape) lives in ``test_library_identity_client.py``, which drives a real
``httpx.Client`` through ``httpx.MockTransport`` and therefore cannot live in
this file: the autouse guard below replaces ``httpx.Client.send`` outright.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from scr.integrations.library_access import (
    LibraryIdentityDenied,
    LibraryIdentityEvidence,
    LibraryIdentityUnavailable,
    RavenLibraryIdentityResolver,
    initialize_isolated_library_runtime,
    library_student_record_required_from_environment,
    require_library_deployment_environment,
)
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.library.contracts import canonical_course_ref, canonical_lms_course_ref

_PROGRAM = "طب الأسنان السريري المتقدم"
_SEMESTER = "term 1"
_COURSE = "anatomy-101"
_COURSE_REF = canonical_course_ref(_PROGRAM, 2, _SEMESTER, _COURSE)
_OWNER = "student@example.invalid"


@pytest.fixture(autouse=True)
def forbid_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Identity resolution in this file must be driven by an injected port."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


class _Result:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def mappings(self) -> "_Result":
        return self

    def all(self) -> list[dict[str, object]]:
        return list(self._rows)


class _Session:
    """Only our own catalogue table answers here; anything else is a failure."""

    def __init__(
        self,
        *,
        node_refs: list[str] | None = None,
        linked_lms_ref: object = None,
        lms_nodes: list[dict[str, object]] | None = None,
    ) -> None:
        self.node_refs = node_refs if node_refs is not None else [_COURSE_REF]
        self.linked_lms_ref = linked_lms_ref
        # Canonical LMS course nodes (ق-W): source_system='lms', kind='course'.
        self.lms_nodes = lms_nodes if lms_nodes is not None else []
        self.executed: list[tuple[str, dict[str, object]]] = []

    def execute(self, statement, values: dict[str, object]) -> _Result:
        query = str(statement)
        self.executed.append((query, dict(values)))
        if "information_schema.COLUMNS" in query:
            return _Result(
                [
                    {"table_name": "rag_library_nodes", "column_name": name}
                    for name in (
                        "kind",
                        "course_ref",
                        "source_context",
                        "course_source_id",
                        "study_level",
                        "semester_ref",
                        "source_system",
                        "source_id",
                        "lms_course_ref",
                    )
                ]
            )
        if "FROM rag_library_nodes" in query:
            if "SELECT DISTINCT" in query:
                return _Result([{"course_ref": value} for value in self.node_refs])
            if "source_system = :source_system" in query:
                assert values["source_system"] == "lms"
                wanted = {value for key, value in values.items() if key.startswith("lms_")}
                return _Result([row for row in self.lms_nodes if row["lms_course_ref"] in wanted])
            return _Result(
                [
                    {
                        "course_ref": value,
                        "source_context": _PROGRAM,
                        "course_source_id": _COURSE,
                        "study_level": 2,
                        "semester_ref": _SEMESTER,
                        "lms_course_ref": self.linked_lms_ref,
                    }
                    for value in self.node_refs
                ]
            )
        raise AssertionError(f"unexpected query against a table we do not own: {query}")


class _Client:
    def __init__(self, evidence: object) -> None:
        self._evidence = evidence
        self.requested: list[str] = []

    def fetch(self, owner_user_id: str) -> object:
        self.requested.append(owner_user_id)
        if isinstance(self._evidence, Exception):
            raise self._evidence
        return self._evidence

    # The rest of ``StudentIdentityPort``: the resolver now takes only a typed port.
    def fetch_fresh(self, owner_user_id: str) -> object:
        return self.fetch(owner_user_id)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        raise AssertionError("not used by these tests")

    def close(self) -> None:
        return None


def _evidence(
    *,
    owner: str = _OWNER,
    enabled: bool = True,
    roles: tuple[str, ...] = ("Student",),
    program: str | None = _PROGRAM,
    courses: tuple[str, ...] = (_COURSE,),
    lms: tuple[str, ...] = (),
    has_student_record: bool | None = True,
) -> LibraryIdentityEvidence:
    return LibraryIdentityEvidence(
        owner_user_id=owner,
        enabled=enabled,
        roles=frozenset(roles),
        program=program,
        course_source_ids=frozenset(courses),
        lms_course_ids=frozenset(lms),
        has_student_record=has_student_record,
    )


def _resolver(session: _Session, client: _Client) -> RavenLibraryIdentityResolver:
    return RavenLibraryIdentityResolver(lambda: nullcontext(session), identity_client=client)


def test_student_actor_is_built_from_raven_evidence_and_our_own_catalogue() -> None:
    session = _Session()

    actor = _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert actor.owner_user_id == _OWNER
    assert actor.roles == frozenset()
    assert actor.allowed_course_refs == frozenset({_COURSE_REF})
    # Only the catalogue table we own was read.
    assert all(
        "rag_library_nodes" in statement or "information_schema" in statement
        for statement, _values in session.executed
    )


@pytest.mark.parametrize("record", [False, None])
@pytest.mark.parametrize("role", ["Student", "LMS Student"])
def test_student_record_is_required_before_any_catalogue_read(record, role) -> None:
    session = _Session()
    evidence = _evidence(roles=(role,), has_student_record=record)
    with pytest.raises(LibraryIdentityDenied, match="student record"):
        _resolver(session, _Client(evidence)).resolve(owner_user_id=_OWNER)
    assert session.executed == []


@pytest.mark.parametrize("record", [False, None])
def test_explicit_compatibility_policy_allows_old_student_evidence(record) -> None:
    resolver = RavenLibraryIdentityResolver(
        lambda: nullcontext(_Session()),
        identity_client=_Client(_evidence(has_student_record=record)),
        require_student_record=False,
    )
    assert resolver.resolve(owner_user_id=_OWNER).allowed_course_refs == frozenset({_COURSE_REF})


@pytest.mark.parametrize("record", [False, None])
def test_moderator_does_not_need_a_student_record(record) -> None:
    actor = _resolver(
        _Session(), _Client(_evidence(roles=("Moderator", "Student"), has_student_record=record))
    ).resolve(owner_user_id=_OWNER)
    assert actor.roles == frozenset({"moderator"})


@pytest.mark.parametrize("raw, expected", [(None, True), ("", True), ("true", True), (" TRUE ", True), ("false", False), (" FALSE ", False)])
def test_student_record_environment_policy_is_strict_and_defaults_on(monkeypatch, raw, expected) -> None:
    monkeypatch.delenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", raising=False)
    if raw is not None:
        monkeypatch.setenv("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", raw)
    assert library_student_record_required_from_environment() is expected


@pytest.mark.parametrize("raw", ["1", "0", "yes", "off", "null", "private-value"])
def test_invalid_student_record_environment_policy_refuses_startup_without_value(monkeypatch, raw) -> None:
    monkeypatch.setenv("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", raw)
    with pytest.raises(RuntimeError, match="^RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD must be true or false$"):
        _resolver(_Session(), _Client(_evidence()))


def test_resolver_uses_the_shared_canonical_course_reference_for_arabic_and_spaced_catalog_values() -> None:
    session = _Session()

    actor = _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset(
        {canonical_course_ref(_PROGRAM, 2, _SEMESTER, _COURSE)}
    )
    course_lookup = next(
        values
        for statement, values in session.executed
        if "FROM rag_library_nodes" in statement and "IN (" in statement
    )
    assert course_lookup == {"course_0": _COURSE, "program": _PROGRAM}


def test_moderator_needs_no_enrollment_evidence_and_sees_the_imported_catalogue() -> None:
    session = _Session()

    actor = _resolver(
        session, _Client(_evidence(roles=("Moderator",), program=None, courses=()))
    ).resolve(owner_user_id=_OWNER)

    assert actor.roles == frozenset({"moderator"})
    assert actor.allowed_course_refs == frozenset({_COURSE_REF})


@pytest.mark.parametrize(
    "overrides",
    [
        {"enabled": False},
        {"roles": ("Guest",)},
        {"courses": ()},
    ],
)
def test_resolver_denies_disabled_unrolled_or_unenrolled_identity(overrides: dict[str, object]) -> None:
    with pytest.raises(LibraryIdentityDenied):
        _resolver(_Session(), _Client(_evidence(**overrides))).resolve(owner_user_id=_OWNER)


@pytest.mark.parametrize("role", ["Student", "LMS Student"])
def test_either_student_role_grants_a_course_bound_actor(role: str) -> None:
    actor = _resolver(_Session(), _Client(_evidence(roles=(role,)))).resolve(owner_user_id=_OWNER)

    assert actor.roles == frozenset()
    assert actor.allowed_course_refs == frozenset({_COURSE_REF})


def test_resolver_denies_evidence_asserting_a_different_owner() -> None:
    """A response that answers about somebody else is never trusted."""

    with pytest.raises(LibraryIdentityDenied):
        _resolver(_Session(), _Client(_evidence(owner="other@example.invalid"))).resolve(
            owner_user_id=_OWNER
        )


def test_resolver_fails_closed_when_raven_is_unreachable() -> None:
    unreachable = LibraryIdentityUnavailable("library identity source is unavailable")

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_Session(), _Client(unreachable)).resolve(owner_user_id=_OWNER)


def test_resolver_fails_closed_when_the_identity_port_returns_an_unexpected_object() -> None:
    """A port that answers with the wrong type grants nothing."""

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_Session(), _Client({"enabled": True, "roles": ["Moderator"]})).resolve(
            owner_user_id=_OWNER
        )


@pytest.mark.parametrize(
    "owner",
    [
        "student@example.invalid ",
        " student@example.invalid",
        "student @example.invalid",
        "",
        "s" * 141,
        "student\u0000@example.invalid",
    ],
)
def test_identity_with_surrounding_whitespace_is_refused_before_anything_is_read(owner: str) -> None:
    """Trailing space is not a cosmetic difference; it is a second identity.

    The stored identity column is ``utf8mb4_unicode_ci``, whose comparison
    semantics *ignore trailing spaces*.  ``"student "`` and ``"student"`` are
    therefore one identity to every index and every ``WHERE`` clause on that
    column, and two different strings to Python.  Accepting both would let an
    owner-scoped query and an owner-scoped unique constraint disagree about
    who owns a row, which is exactly the shape of bug the dropped foreign key
    used to make impossible.  The resolver must refuse before it asks Raven
    anything, so a malformed identity never even becomes a request.
    """

    session = _Session()
    client = _Client(_evidence())

    with pytest.raises(LibraryIdentityDenied):
        _resolver(session, client).resolve(owner_user_id=owner)

    assert client.requested == []
    assert session.executed == []


def test_resolver_reports_a_missing_catalogue_schema_as_unavailable() -> None:
    class _MissingSchemaSession(_Session):
        def execute(self, statement, values: dict[str, object]) -> _Result:
            if "information_schema.COLUMNS" in str(statement):
                return _Result([{"table_name": "rag_library_nodes", "column_name": "kind"}])
            raise AssertionError("catalogue reads must stop after schema validation")

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_MissingSchemaSession(), _Client(_evidence())).resolve(owner_user_id=_OWNER)


@pytest.mark.parametrize(
    ("node_refs", "reason"),
    [
        # F1: the one enrolled course is skipped, so nothing is left to grant.
        ([], "course access"),
        # An ambiguous catalogue is broken, not missing: it denies outright.
        ([_COURSE_REF, _COURSE_REF], "curriculum"),
    ],
)
def test_resolver_denies_an_empty_union_or_an_ambiguous_curriculum_for_an_enrolled_course(
    node_refs: list[str], reason: str
) -> None:
    with pytest.raises(LibraryIdentityDenied, match=reason):
        _resolver(_Session(node_refs=node_refs), _Client(_evidence())).resolve(
            owner_user_id=_OWNER
        )


def test_unknown_level_catalog_is_visible_to_moderator_but_never_grants_student_access() -> None:
    unknown_ref = canonical_course_ref(_PROGRAM, 0, _SEMESTER, _COURSE)

    class _UnknownLevelSession(_Session):
        def execute(self, statement, values: dict[str, object]) -> _Result:
            query = str(statement)
            if "FROM rag_library_nodes" in query and "SELECT DISTINCT" not in query:
                return _Result(
                    [
                        {
                            "course_ref": unknown_ref,
                            "source_context": _PROGRAM,
                            "course_source_id": _COURSE,
                            "study_level": 0,
                            "semester_ref": _SEMESTER,
                        }
                    ]
                )
            return super().execute(statement, values)

    moderator = _resolver(
        _UnknownLevelSession(node_refs=[unknown_ref]), _Client(_evidence(roles=("Moderator",)))
    ).resolve(owner_user_id=_OWNER)
    assert moderator.allowed_course_refs == frozenset({unknown_ref})

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_UnknownLevelSession(), _Client(_evidence())).resolve(owner_user_id=_OWNER)


# --- M13, T5: LMS enrolments grant courses (decision ق-W) -------------------
#
# A student's courses are the union of (1) the programme courses, (2) the
# ``lms_course_ref`` those programme course nodes are linked to, and (3) the
# canonical ref of every enrolled LMS Course whose canonical node exists.
# The SQL itself runs on MariaDB in ``test_library_access_lms_enrolment.py``.

_LMS_COURSE = "OPH-101"
_LMS_REF = canonical_lms_course_ref(_LMS_COURSE)
_OTHER_LMS_COURSE = "PHYS-101"
_OTHER_LMS_REF = canonical_lms_course_ref(_OTHER_LMS_COURSE)


def _lms_node(name: str, **overrides: object) -> dict[str, object]:
    ref = canonical_lms_course_ref(name)
    return {"course_ref": ref, "source_id": name, "lms_course_ref": ref, **overrides}


def test_an_lms_only_student_is_granted_the_canonical_lms_course() -> None:
    """Before T5 this student was refused: "library enrollment is unavailable"."""

    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(
        session, _Client(_evidence(program=None, courses=(), lms=(_LMS_COURSE,)))
    ).resolve(owner_user_id=_OWNER)

    assert actor.roles == frozenset()
    assert actor.allowed_course_refs == frozenset({_LMS_REF})
    lookup = next(values for statement, values in session.executed if "source_system" in statement)
    assert lookup == {"lms_0": _LMS_REF, "source_system": "lms"}


def test_programme_and_lms_enrolments_are_a_union() -> None:
    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(session, _Client(_evidence(lms=(_LMS_COURSE,)))).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF, _LMS_REF})


def _lms_lookups(session: _Session) -> list[dict[str, object]]:
    return [values for statement, values in session.executed if "source_system" in statement]


def test_a_programme_course_grants_the_lms_course_it_is_linked_to() -> None:
    session = _Session(linked_lms_ref=_LMS_REF, lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF, _LMS_REF})
    assert _lms_lookups(session) == [{"lms_0": _LMS_REF, "source_system": "lms"}]


def test_a_linked_lms_reference_without_a_canonical_node_grants_nothing_and_denies_nothing() -> None:
    """A link is only a candidate: like an enrolment, it needs the canonical node (ق-W)."""

    session = _Session(linked_lms_ref=_LMS_REF, lms_nodes=[])

    actor = _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF})
    assert _lms_lookups(session) == [{"lms_0": _LMS_REF, "source_system": "lms"}]


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_id": _OTHER_LMS_COURSE},
        {"source_id": None},
        {"source_id": " "},
        {"course_ref": _COURSE_REF},
    ],
)
def test_a_linked_lms_node_that_breaks_the_canonical_rule_fails_closed(
    overrides: dict[str, object],
) -> None:
    session = _Session(linked_lms_ref=_LMS_REF, lms_nodes=[_lms_node(_LMS_COURSE, **overrides)])

    with pytest.raises(LibraryIdentityUnavailable, match="LMS catalogue"):
        _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)


def test_a_link_and_an_enrolment_to_the_same_lms_course_share_one_canonical_lookup() -> None:
    """Both sources resolve to the one canonical ref, checked once, not per source.

    The returned set cannot show a duplicate (it is a ``frozenset``); what can
    fail is the lookup: one catalogue read binding the shared ref exactly once.
    The de-duplicated course *list* the student picks from is T15's.
    """

    session = _Session(linked_lms_ref=_LMS_REF, lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(session, _Client(_evidence(lms=(_LMS_COURSE,)))).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF, _LMS_REF})
    assert _lms_lookups(session) == [{"lms_0": _LMS_REF, "source_system": "lms"}]


def test_a_programme_only_student_reads_no_lms_catalogue() -> None:
    session = _Session()

    actor = _resolver(session, _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF})
    assert not any("source_system" in statement for statement, _values in session.executed)


def test_an_lms_course_without_a_node_grants_nothing_and_denies_nothing() -> None:
    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(
        session, _Client(_evidence(lms=(_LMS_COURSE, _OTHER_LMS_COURSE)))
    ).resolve(owner_user_id=_OWNER)

    assert actor.allowed_course_refs == frozenset({_COURSE_REF, _LMS_REF})
    assert _OTHER_LMS_REF not in actor.allowed_course_refs


def test_an_lms_only_student_whose_courses_have_no_node_is_still_denied() -> None:
    with pytest.raises(LibraryIdentityDenied, match="course access"):
        _resolver(
            _Session(lms_nodes=[]), _Client(_evidence(program=None, courses=(), lms=(_LMS_COURSE,)))
        ).resolve(owner_user_id=_OWNER)


def test_a_student_with_no_enrolment_of_either_kind_is_denied_before_any_catalogue_read() -> None:
    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE)])

    with pytest.raises(LibraryIdentityDenied, match="enrollment"):
        _resolver(session, _Client(_evidence(program=None, courses=(), lms=()))).resolve(
            owner_user_id=_OWNER
        )
    assert all("information_schema" in statement for statement, _values in session.executed)


def test_programme_courses_without_a_programme_are_still_invalid_evidence() -> None:
    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE)])

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(session, _Client(_evidence(program=None, lms=(_LMS_COURSE,)))).resolve(
            owner_user_id=_OWNER
        )


def test_an_unmapped_programme_course_is_skipped_and_the_lms_enrolment_still_grants() -> None:
    """F1 (T17 §9-a) replaces the T5 pin that denied this student outright.

    The old test, ``test_an_unmapped_programme_course_still_denies_even_with_an_lms_enrolment``,
    recorded the owner's open question.  The answer: a programme course with
    no node grants nothing and denies nothing, like an LMS Course with no
    node, so T17's student B sees the LMS course.
    """

    actor = _resolver(
        _Session(node_refs=[], lms_nodes=[_lms_node(_LMS_COURSE)]),
        _Client(_evidence(lms=(_LMS_COURSE,))),
    ).resolve(owner_user_id=_OWNER)

    assert actor.roles == frozenset()
    assert actor.allowed_course_refs == frozenset({_LMS_REF})


def test_an_unmapped_programme_course_beside_a_mapped_one_grants_only_the_mapped_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The fake catalogue holds a node for ``_COURSE`` only; the other is skipped and counted."""

    unimported = "PHYSIO-202"
    session = _Session()

    with caplog.at_level(logging.DEBUG, logger="rag.library.api"):
        actor = _resolver(session, _Client(_evidence(courses=(_COURSE, unimported)))).resolve(
            owner_user_id=_OWNER
        )

    assert actor.allowed_course_refs == frozenset({_COURSE_REF})
    # Both enrolled courses were asked for, in one lookup.
    lookup = next(values for statement, values in session.executed if "course_source_id IN" in statement)
    assert {lookup["course_0"], lookup["course_1"]} == {_COURSE, unimported}
    records = [record for record in caplog.records if record.name == "rag.library.api"]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (logging.DEBUG, "library_identity_unimported_programme_courses_skipped count=1")
    ]
    # A fixed message and a count: no identity, programme or course travels.
    for record in records:
        rendered = f"{record.getMessage()} {record.args!r} {record.__dict__!r}"
        for secret in (_OWNER, _PROGRAM, _COURSE, unimported):
            assert secret not in rendered


def test_an_unmapped_programme_course_logs_nothing_at_info_on_repeated_resolves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``resolve`` is uncached and runs per request: the skip must not be an INFO line each time."""

    with caplog.at_level(logging.INFO, logger="rag.library.api"):
        for _ in range(3):
            actor = _resolver(
                _Session(), _Client(_evidence(courses=(_COURSE, "PHYSIO-202")))
            ).resolve(owner_user_id=_OWNER)
            assert actor.allowed_course_refs == frozenset({_COURSE_REF})

    assert [record for record in caplog.records if record.name == "rag.library.api"] == []


def test_a_fully_mapped_programme_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="rag.library.api"):
        _resolver(_Session(), _Client(_evidence())).resolve(owner_user_id=_OWNER)

    assert [record for record in caplog.records if record.name == "rag.library.api"] == []


def test_only_unmapped_programme_courses_and_no_lms_enrolment_is_still_denied() -> None:
    with pytest.raises(LibraryIdentityDenied, match="course access"):
        _resolver(
            _Session(node_refs=[]), _Client(_evidence(courses=(_COURSE, "PHYSIO-202")))
        ).resolve(owner_user_id=_OWNER)


def test_an_ambiguous_programme_course_still_denies_even_with_a_mapped_course_and_an_lms_enrolment() -> None:
    """Skipping is for a *missing* node only; several nodes is a broken catalogue."""

    with pytest.raises(LibraryIdentityDenied, match="curriculum"):
        _resolver(
            _Session(node_refs=[_COURSE_REF, _COURSE_REF], lms_nodes=[_lms_node(_LMS_COURSE)]),
            _Client(_evidence(courses=(_COURSE, "PHYSIO-202"), lms=(_LMS_COURSE,))),
        ).resolve(owner_user_id=_OWNER)


def test_a_programme_node_that_breaks_the_canonical_rule_still_fails_closed_beside_an_lms_enrolment() -> None:
    """A wrong ``course_ref`` is never skipped as if it were missing."""

    wrong = canonical_course_ref(_PROGRAM, 3, _SEMESTER, _COURSE)

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(
            _Session(node_refs=[wrong], lms_nodes=[_lms_node(_LMS_COURSE)]),
            _Client(_evidence(lms=(_LMS_COURSE,))),
        ).resolve(owner_user_id=_OWNER)


@pytest.mark.parametrize(
    "linked",
    ["lms-course/" + "A" * 64, "course/" + "a" * 64, "free text", "", 7],
)
def test_a_malformed_linked_lms_reference_fails_closed(linked: object) -> None:
    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_Session(linked_lms_ref=linked), _Client(_evidence())).resolve(owner_user_id=_OWNER)


@pytest.mark.parametrize(
    "overrides",
    [
        {"source_id": _OTHER_LMS_COURSE},
        {"course_ref": _COURSE_REF},
        {"course_ref": None},
    ],
)
def test_an_lms_node_that_breaks_the_canonical_rule_fails_closed(overrides: dict[str, object]) -> None:
    session = _Session(lms_nodes=[_lms_node(_LMS_COURSE, **overrides)])

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(session, _Client(_evidence(program=None, courses=(), lms=(_LMS_COURSE,)))).resolve(
            owner_user_id=_OWNER
        )


@pytest.mark.parametrize("missing", ["source_system", "source_id", "lms_course_ref"])
def test_a_catalogue_without_the_lms_columns_is_unavailable(missing: str) -> None:
    class _OldSchemaSession(_Session):
        def execute(self, statement, values: dict[str, object]) -> _Result:
            result = super().execute(statement, values)
            if "information_schema.COLUMNS" in str(statement):
                return _Result([row for row in result.all() if row["column_name"] != missing])
            return result

    with pytest.raises(LibraryIdentityUnavailable):
        _resolver(_OldSchemaSession(), _Client(_evidence())).resolve(owner_user_id=_OWNER)


def test_a_moderator_with_lms_enrolments_still_sees_the_whole_catalogue() -> None:
    session = _Session(node_refs=[_COURSE_REF, _LMS_REF], lms_nodes=[_lms_node(_LMS_COURSE)])

    actor = _resolver(
        session, _Client(_evidence(roles=("Moderator",), program=None, courses=(), lms=(_LMS_COURSE,)))
    ).resolve(owner_user_id=_OWNER)

    assert actor.roles == frozenset({"moderator"})
    assert actor.allowed_course_refs == frozenset({_COURSE_REF, _LMS_REF})


def _library_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_LIBRARY_ORIGINAL_ROOT", str(tmp_path))
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    monkeypatch.setenv(
        "RAVEN_LIBRARY_IDENTITY_URL",
        "https://raven.example.invalid/api/method/raven_chat_bridge.native_reader.library_identity",
    )
    monkeypatch.delenv("RAVEN_BRIDGE_CALLBACK_HOST", raising=False)


def _app() -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            raven_chat_session_factory=lambda: nullcontext(_Session()),
            raven_chat_settings=SimpleNamespace(site="raven.localhost"),
            raven_service_auth_settings=ServiceAuthSettings(
                mode="development",
                environment="development",
                authority=None,
                keys=(),
                replay_redis_url=None,
            ),
        )
    )


def test_library_runtime_requires_an_explicit_isolated_storage_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    app = _app()

    monkeypatch.delenv("RAG_LIBRARY_ENABLED", raising=False)
    assert initialize_isolated_library_runtime(app) is None
    assert app.state.rag_library_runtime is None

    _library_environment(monkeypatch, tmp_path)
    runtime = initialize_isolated_library_runtime(app)

    assert runtime is app.state.rag_library_runtime
    assert runtime.original_store._root == tmp_path.resolve()
    assert isinstance(runtime.identity_resolver, RavenLibraryIdentityResolver)


_IDENTITY_URL = "https://raven.example.invalid/api/method/raven_chat_bridge.native_reader.library_identity"
_CALLBACK_URL = "https://raven.example.invalid/api/method/raven_chat_bridge.events.deliver_job_result"


def _signed_production_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """A complete signed production library deployment (synthetic values only)."""

    _library_environment(monkeypatch, tmp_path)
    for name, value in {
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "production",
        "RAVEN_SERVICE_AUTH_MODE": "signed",
        "RAVEN_SERVICE_AUTH_AUTHORITY": "rag-api.example.invalid:8443",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE": "/run/rag-secrets/api-runtime.json",
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL": "redis://auth-replay:6379/0",
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP": "false",
        "RAVEN_BRIDGE_CALLBACK_URL": _CALLBACK_URL,
        "RAVEN_LIBRARY_IDENTITY_URL": _IDENTITY_URL,
    }.items():
        monkeypatch.setenv(name, value)


def test_the_gate_accepts_a_complete_signed_production_deployment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _signed_production_environment(monkeypatch, tmp_path)
    assert require_library_deployment_environment() == "production"
    # An absent plain-HTTP switch is as good as the literal "false".
    monkeypatch.delenv("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP")
    assert require_library_deployment_environment() == "production"


def test_the_gate_still_accepts_isolated_with_nothing_else_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # Unchanged isolated behaviour: no production precondition applies to it,
    # including the private plain-HTTP bridge transport.
    _signed_production_environment(monkeypatch, tmp_path)
    for name in (
        "RAVEN_SERVICE_AUTH_MODE",
        "RAVEN_SERVICE_AUTH_AUTHORITY",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE",
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL",
        "RAVEN_BRIDGE_CALLBACK_URL",
    ):
        monkeypatch.delenv(name)
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", "true")
    monkeypatch.setenv(
        "RAVEN_LIBRARY_IDENTITY_URL",
        "http://raven-bridge:8000/api/method/raven_chat_bridge.native_reader.library_identity",
    )
    assert require_library_deployment_environment() == "isolated"


@pytest.mark.parametrize("environment", ["", "development", "staging", "Isolated-ish"])
def test_the_gate_refuses_any_environment_but_isolated_or_production(
    environment: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _signed_production_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", environment)
    with pytest.raises(RuntimeError, match="isolated or signed production deployment"):
        require_library_deployment_environment()
    with pytest.raises(RuntimeError, match="isolated or signed production deployment"):
        initialize_isolated_library_runtime(_app())


def test_development_is_accepted_only_with_the_dev_static_identity_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "development")
    for source in ("", "frappe_rest", "static"):
        monkeypatch.setenv("LIBRARY_IDENTITY_SOURCE", source)
        with pytest.raises(RuntimeError, match="isolated or signed production deployment"):
            require_library_deployment_environment(integration_mode="rest")
    monkeypatch.setenv("LIBRARY_IDENTITY_SOURCE", "dev_static")
    assert require_library_deployment_environment(integration_mode="rest") == "development"
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "staging")
    with pytest.raises(RuntimeError, match="isolated or signed production deployment"):
        require_library_deployment_environment(integration_mode="rest")


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("RAVEN_SERVICE_AUTH_MODE", None, "RAVEN_SERVICE_AUTH_MODE"),
        ("RAVEN_SERVICE_AUTH_MODE", "development", "RAVEN_SERVICE_AUTH_MODE=signed"),
        ("RAVEN_SERVICE_AUTH_MODE", "unsigned", "RAVEN_SERVICE_AUTH_MODE=signed"),
        ("RAVEN_SERVICE_AUTH_AUTHORITY", None, "RAVEN_SERVICE_AUTH_AUTHORITY"),
        ("RAVEN_SERVICE_AUTH_KEYRING_FILE", None, "RAVEN_SERVICE_AUTH_KEYRING_FILE"),
        ("RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL", " ", "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL"),
        ("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", "true", "ALLOW_INSECURE_SAME_HOST_HTTP"),
        ("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", "yes", "ALLOW_INSECURE_SAME_HOST_HTTP"),
        ("RAVEN_BRIDGE_CALLBACK_URL", None, "RAVEN_BRIDGE_CALLBACK_URL"),
        (
            "RAVEN_BRIDGE_CALLBACK_URL",
            "http://raven-bridge:8000/api/method/raven_chat_bridge.events.deliver_job_result",
            "HTTPS RAVEN_BRIDGE_CALLBACK_URL",
        ),
        ("RAVEN_LIBRARY_IDENTITY_URL", None, "RAVEN_LIBRARY_IDENTITY_URL"),
        (
            "RAVEN_LIBRARY_IDENTITY_URL",
            "http://raven-bridge:8000/api/method/raven_chat_bridge.native_reader.library_identity",
            "HTTPS RAVEN_LIBRARY_IDENTITY_URL",
        ),
    ],
)
def test_the_gate_refuses_production_without_every_signed_precondition(
    name: str, value: str | None, message: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _signed_production_environment(monkeypatch, tmp_path)
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=message):
        require_library_deployment_environment()
    # The API mounts nothing, before any root, session or identity work.
    app = _app()
    with pytest.raises(RuntimeError, match=message):
        initialize_isolated_library_runtime(app)
    assert getattr(app.state, "rag_library_runtime", None) is None


def test_the_dispatcher_shares_the_same_gate(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import scr.integrations.raven_job_service as jobs

    _signed_production_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "development")
    with pytest.raises(RuntimeError, match="RAVEN_SERVICE_AUTH_MODE=signed"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "development")
    with pytest.raises(RuntimeError, match="isolated or signed production deployment"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )


def test_library_runtime_refuses_to_mount_without_a_configured_identity_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A library with no identity source must not start, never run open."""

    _library_environment(monkeypatch, tmp_path)
    monkeypatch.delenv("RAVEN_LIBRARY_IDENTITY_URL", raising=False)

    with pytest.raises(RuntimeError, match="RAVEN_LIBRARY_IDENTITY_URL"):
        initialize_isolated_library_runtime(_app())


# ---------------------------------------------------------------------------
# WS4: in rest mode the production gate asks for FRAPPE_REST_* instead
# ---------------------------------------------------------------------------

_REST_PRODUCTION = {
    "FRAPPE_REST_BASE_URL": "https://campus.example.invalid",
    "FRAPPE_REST_ASSISTANT_KEY_FILE": "/run/frappe-rest/assistant.key",
    "FRAPPE_REST_SERVICE_KEY_FILE": "/run/frappe-rest/service.key",
    "FRAPPE_REST_ASSISTANT_USER": "assistant@campus.example.invalid",
}


def _signed_rest_production_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _signed_production_environment(monkeypatch, tmp_path)
    # The bridge URLs are not read in rest mode.
    monkeypatch.delenv("RAVEN_BRIDGE_CALLBACK_URL")
    monkeypatch.delenv("RAVEN_LIBRARY_IDENTITY_URL")
    for name, value in _REST_PRODUCTION.items():
        monkeypatch.setenv(name, value)


def test_ws4_the_rest_gate_accepts_a_signed_production_deployment_without_bridge_urls(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _signed_rest_production_environment(monkeypatch, tmp_path)
    assert require_library_deployment_environment(integration_mode="rest") == "production"
    # The bridge mode still needs its two URLs (the default is unchanged).
    with pytest.raises(RuntimeError, match="RAVEN_BRIDGE_CALLBACK_URL, RAVEN_LIBRARY_IDENTITY_URL"):
        require_library_deployment_environment()


@pytest.mark.parametrize("name", sorted(_REST_PRODUCTION))
def test_ws4_the_rest_gate_names_each_missing_frappe_rest_setting(
    name: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _signed_rest_production_environment(monkeypatch, tmp_path)
    monkeypatch.delenv(name)
    with pytest.raises(RuntimeError, match=f"requires {name}$"):
        require_library_deployment_environment(integration_mode="rest")


def test_ws4_the_rest_gate_requires_an_https_frappe_base_url(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _signed_rest_production_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("FRAPPE_REST_BASE_URL", "http://campus.example.invalid")
    with pytest.raises(RuntimeError, match="requires an HTTPS FRAPPE_REST_BASE_URL"):
        require_library_deployment_environment(integration_mode="rest")
    with pytest.raises(RuntimeError, match="known Raven integration mode"):
        require_library_deployment_environment(integration_mode="bridge")  # type: ignore[arg-type]


def test_the_catalogue_schema_is_checked_once_per_resolver_and_a_failure_is_not_remembered() -> None:
    """Capacity review 2026-11-09 (D1): one information_schema read per process, not per question."""

    class _FlakySchemaSession(_Session):
        healthy = False

        def execute(self, statement, values: dict[str, object]) -> _Result:
            if "information_schema.COLUMNS" in str(statement) and not _FlakySchemaSession.healthy:
                self.executed.append((str(statement), values))
                return _Result([{"table_name": "rag_library_nodes", "column_name": "kind"}])
            return super().execute(statement, values)

    session = _FlakySchemaSession()
    resolver = _resolver(session, _Client(_evidence()))
    with pytest.raises(LibraryIdentityUnavailable):
        resolver.resolve(owner_user_id=_OWNER)
    _FlakySchemaSession.healthy = True
    resolver.resolve(owner_user_id=_OWNER)
    resolver.resolve(owner_user_id=_OWNER)
    schema_reads = [statement for statement, _values in session.executed if "information_schema" in statement]
    assert len(schema_reads) == 2, "the failed check is retried, then the success is kept"
