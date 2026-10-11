"""Library identity now comes from Raven, never from the university database.

This file drives ``RavenLibraryIdentityResolver`` with an *injected* identity
client, so nothing here opens a socket and nothing here reads a ``tab*``
table.  The HTTP contract itself (signing, status mapping, caching, response
shape) lives in ``test_library_identity_client.py``, which drives a real
``httpx.Client`` through ``httpx.MockTransport`` and therefore cannot live in
this file: the autouse guard below replaces ``httpx.Client.send`` outright.
"""

from __future__ import annotations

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
)
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.library.contracts import canonical_course_ref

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

    def __init__(self, *, node_refs: list[str] | None = None) -> None:
        self.node_refs = node_refs if node_refs is not None else [_COURSE_REF]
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
                    )
                ]
            )
        if "FROM rag_library_nodes" in query:
            if "SELECT DISTINCT" in query:
                return _Result([{"course_ref": value} for value in self.node_refs])
            return _Result(
                [
                    {
                        "course_ref": value,
                        "source_context": _PROGRAM,
                        "course_source_id": _COURSE,
                        "study_level": 2,
                        "semester_ref": _SEMESTER,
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


def _evidence(
    *,
    owner: str = _OWNER,
    enabled: bool = True,
    roles: tuple[str, ...] = ("Student",),
    program: str | None = _PROGRAM,
    courses: tuple[str, ...] = (_COURSE,),
) -> LibraryIdentityEvidence:
    return LibraryIdentityEvidence(
        owner_user_id=owner,
        enabled=enabled,
        roles=frozenset(roles),
        program=program,
        course_source_ids=frozenset(courses),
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


@pytest.mark.parametrize("node_refs", [[], [_COURSE_REF, _COURSE_REF]])
def test_resolver_rejects_missing_or_ambiguous_imported_curriculum_for_an_enrolled_course(
    node_refs: list[str],
) -> None:
    with pytest.raises(LibraryIdentityDenied):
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


def test_library_runtime_rejects_a_non_isolated_or_unspecified_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "production")

    with pytest.raises(RuntimeError, match="isolated"):
        initialize_isolated_library_runtime(app)


def test_library_runtime_refuses_to_mount_without_a_configured_identity_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A library with no identity source must not start, never run open."""

    _library_environment(monkeypatch, tmp_path)
    monkeypatch.delenv("RAVEN_LIBRARY_IDENTITY_URL", raising=False)

    with pytest.raises(RuntimeError, match="RAVEN_LIBRARY_IDENTITY_URL"):
        initialize_isolated_library_runtime(_app())
