"""Raven-resolved identity evidence for the isolated RAG library.

Identity comes from Raven, over HTTP, through our API
-----------------------------------------------------
This adapter used to open the configured SQLAlchemy session and
``SELECT`` from ``tabUser``, ``tabStudent``, ``tabHas Role`` and
``tabProgram Enrollment*``.  That was a direct read of the university's own
database.  Once the assistant schema moved into a database we own
(``scr/DB/migration.py``) it was also a *cross-database* read, and it
contradicted the fixed architecture: our API is the only backend, identity
comes from Raven through that API, and nothing in the university's data,
server, backend or database is read directly.

What replaces it:

* **Identity, enrolment and role evidence** arrive from the Raven bridge as a
  signed (RFC 9421) ``POST`` to one whitelisted method.  No Frappe table name
  appears in this module any more, and a structural test
  (``test/scr/integrations/test_library_identity_boundary.py``) proves it.
* **Curriculum mapping stays local.**  Turning the enrolled course
  identifiers Raven reports into ``course_ref`` values is a read of
  ``rag_library_nodes`` -- *our* table, in *our* database, under our own
  canonical reference rule (``canonical_course_ref``).  Pushing that into
  Raven would make Raven depend on our schema and our reference format; it
  stays here.
* **LMS enrolments grant too (M13, T5, decision ق-W).**  The bridge adds the
  student's ``LMS Enrollment`` courses as ``lms_course_ids``.  A student's
  courses are the union of (1) the programme courses above, (2) the
  ``lms_course_ref`` those programme course nodes are linked to, and (3)
  ``canonical_lms_course_ref(name)`` for every enrolled LMS Course that has
  its canonical node here (``kind='course'``, ``source_system='lms'``).  An
  enrolled LMS Course with no node grants nothing and denies nothing.  A
  bridge older than T5 omits the key, which reads as no LMS enrolment.
* **Student membership is separate from programme enrolment (M13, H1).**
  Students need signed ``has_student_record: true`` before catalogue access;
  moderators do not. Missing evidence is unknown and denied by default.
  Only an explicit local/test compatibility policy opts out of that check.
  A Student with LMS courses needs no programme enrolment.
* **An unimported programme course is skipped, not fatal (M13, F1).**  A
  ``Program Enrollment`` course with no node here grants nothing and denies
  nothing, exactly like an LMS Course with no node: before F1 it denied the
  whole identity, LMS courses included, which locked out every real student
  whose programme has a course not yet imported (T17 §9-a).  Only the count
  of skipped courses is logged, under a fixed message.  A course with
  *several* nodes, or a node that breaks the canonical rule, is a broken
  catalogue rather than a missing one and still fails closed, and the union
  being empty still denies.

Failure policy: deny, never default
-----------------------------------
An authorization layer that fails open under load is worse than the coupling
it replaced.  Every unresolved outcome denies:

* Raven unreachable, slow, redirecting, 404, 429 or 5xx -> ``LibraryIdentity
  Unavailable`` (HTTP 503).  A *stale cache entry is never served* on error;
  there is deliberately no stale-while-error path.
* An unexpected response shape -> ``LibraryIdentityUnavailable``.  The bridge
  is a dependency whose contract broke, not a student who lacks a grant.
* Disabled identity, missing role, missing enrolment, ambiguous curriculum,
  no course granted at all, or an identity that fails the shape validator ->
  ``LibraryIdentityDenied`` (HTTP 403).

Caching
-------
Resolution is on a hot path, so a *positive* evidence response is cached in
process, per owner, for a short monotonic TTL
(``RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS``, default 30s, 0 disables it).  The
TTL is the bound on how long a just-revoked identity can still resolve.
Denials are **not** cached: a freshly enrolled student must not be locked out
for the TTL, and a cached denial buys nothing -- denial is already the
default.  Failures are not cached either.  The cache is bounded in entry count
so one process cannot grow it without limit, and it is keyed by an identity,
which is exactly the value that must never be logged -- so the one log line
in this module (the count of skipped programme courses) carries a fixed
message and an integer, never an identity, programme or course.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from scr.controllers.basecontroller import DependencyUnavailable, Forbidden
from scr.DB.validation import validate_access_user_id
from scr.shared.env_flags import library_runtime_enabled_from_environment, strict_environment_boolean
from scr.shared.service_auth import (
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthSettings,
    ServicePurpose,
    declared_service_auth_mode,
    legacy_development_mode_enabled,
    sign_service_request,
)
from scr.stores.library.contracts import (
    LibraryActor,
    LibraryConflict,
    LibraryError,
    canonical_course_ref,
    canonical_lms_course_ref,
    identity_epoch_digest,
    is_lms_course_ref,
)
from scr.stores.library.storage import LibraryOriginalStore
from scr.shared.course_outline import CourseOutline, CourseOutlineChapter, CourseOutlinePort  # noqa: F401 -- re-exported for callers
from scr.shared.lms_access import LMS_ACCESS_CONTRACT, LMS_LESSON_AUTHORIZATION_PATH, native_lms_name

# The library API's logger (already a project logger, so the Alembic logging
# pin needs no new name).  It carries only fixed text and counts.
logger = logging.getLogger("rag.library.api")


class LibraryIdentityUnavailable(DependencyUnavailable):
    """Raven could not supply fresh identity evidence for this call."""


class LibraryIdentityDenied(Forbidden):
    """Fresh Raven identity evidence does not permit this library call."""


# The one whitelisted bridge method this adapter calls.  It is pinned as a
# full path rather than derived from ``RAVEN_BRIDGE_CALLBACK_URL`` by string
# surgery on ``deliver_job_result``: that marker already has to be correct in
# one place (``scr/integrations/frappe_native_reader.py``) and copying it here
# would create a second place to keep in sync.  An RFC 9421 signature covers
# the request target, so the path has to match the bridge exactly anyway --
# stating it explicitly is what makes that mismatch a configuration error at
# startup instead of a signature failure at request time.
LIBRARY_IDENTITY_METHOD_PATH = "/api/method/raven_chat_bridge.native_reader.library_identity"

# ``rag_library_nodes`` is the only table this module reads.  It is ours.
_OWNED_IDENTITY_COLUMNS: dict[str, frozenset[str]] = {
    "rag_library_nodes": frozenset(
        {
            "kind",
            "course_ref",
            "source_context",
            "course_source_id",
            "study_level",
            "semester_ref",
            "source_system",
            "source_id",
            "lms_course_ref",
        }
    ),
}

_MODERATOR_ROLE = "Moderator"
_STUDENT_ROLES = frozenset({"Student", "LMS Student"})
# Bounds on what one response may assert.  A bridge that returns thousands of
# roles or courses is a broken dependency, not a very busy student.
_MAX_ROLES = 64
_MAX_COURSES = 512
_MAX_CACHE_ENTRIES = 512

# ``source_system`` of the one canonical node per LMS Course (decision ق-W).
_LMS_SOURCE_SYSTEM = "lms"

# ``lms_course_ids`` is held to ``scr.integrations.lms_contract.
# LmsIdentityExtension`` (``LmsName`` items, at most ``MAX_LMS_COURSE_IDS``,
# none repeated).  That model lives in the ``raven`` slice and this module in
# ``library``; importing it would add a sibling import the boundary ratchet
# counts, so the rule is mirrored here and
# ``test_library_identity_client.py`` pins the mirror to the model -- the
# pattern text and bounds by equality, the behaviour on a shared corpus.
_MAX_LMS_COURSE_IDS = 512
_MAX_LMS_NAME_LENGTH = 140
_LMS_NAME_CONTROL = (
    r"\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
)
_LMS_NAME_PATTERN = rf"^[^\s{_LMS_NAME_CONTROL}](?:[^{_LMS_NAME_CONTROL}]*[^\s{_LMS_NAME_CONTROL}])?$"
_LMS_NAME = re.compile(_LMS_NAME_PATTERN)


@dataclass(frozen=True, slots=True)
class IsolatedLibraryRuntime:
    """Explicitly configured local-only library dependencies for route adapters."""

    session_factory: Callable[[], Any]
    identity_resolver: "RavenLibraryIdentityResolver"
    original_store: LibraryOriginalStore
    site: str | None = None
    account_epoch_resolver: Callable[[str], str] | None = None


@dataclass(frozen=True, slots=True)
class LibraryIdentityEvidence:
    """Exactly what Raven is asked to assert, and nothing more.

    ``course_source_ids`` are Raven's own course identifiers.  They are mapped
    to ``course_ref`` values locally, against our own catalogue.
    ``lms_course_ids`` are the ``LMS Course`` names of the student's ``LMS
    Enrollment`` rows; empty when the bridge predates them.
    """

    owner_user_id: str
    enabled: bool
    roles: frozenset[str]
    program: str | None
    course_source_ids: frozenset[str]
    lms_course_ids: frozenset[str] = frozenset()
    has_student_record: bool | None = None
    #: B10 (release 2026-11-08): the account's creation time as the source
    #: states it; ``None`` when the source does not say.
    account_created: str | None = None

    @property
    def identity_epoch(self) -> str | None:
        """The library's account epoch of this evidence (``identity_epoch_digest``)."""
        if self.account_created is None:
            return None
        return identity_epoch_digest(owner_user_id=self.owner_user_id, created=self.account_created)


@runtime_checkable
class StudentIdentityPort(Protocol):
    """The library's port onto a student's identity and courses (CLAUDE.md §11.2).

    Owned here, by its consumer (``RavenLibraryIdentityResolver``), and
    implemented by both adapter families the composition root chooses between
    by ``RAVEN_INTEGRATION_MODE``:

    * ``legacy_bridge`` -- ``RavenLibraryIdentityClient`` (this module): one
      signed ``POST`` to the deleted bridge's ``library_identity`` method;
    * ``rest`` -- ``RestLibraryIdentityClient``
      (``scr/integrations/frappe_rest/composition.py``): ``User``, ``LMS
      Enrollment`` and Education ``Student`` over Frappe REST.

    Every method fails closed with ``LibraryIdentityDenied`` (an authorization
    answer) or ``LibraryIdentityUnavailable`` (an outage or an invalid
    answer); neither is ever cached.  ``fetch`` may serve a short positive
    cache, ``fetch_fresh`` and ``authorize_lms_lessons`` always read live.
    """

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        """The student's evidence, possibly from a short positive cache."""
        ...

    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        """The student's evidence, read live."""
        ...

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        """Live: the subset of ``lessons`` of a published ``course`` the student may read."""
        ...

    def close(self) -> None: ...


def library_student_record_required_from_environment() -> bool:
    """Old bridge responses grant students only after an explicit policy opt-out."""
    return strict_environment_boolean("RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", default=True)


@dataclass(frozen=True, slots=True)
class RavenLibraryIdentitySettings:
    """Deployment configuration for the one outbound identity call."""

    identity_url: str
    site: str
    service_auth_settings: ServiceAuthSettings | None = field(default=None, repr=False)
    bridge_host: str | None = None
    connect_timeout_seconds: float = 2.0
    request_timeout_seconds: float = 3.0
    cache_seconds: float = 30.0

    @classmethod
    def from_environment(
        cls,
        *,
        service_auth_settings: ServiceAuthSettings | None = None,
        site: str | None = None,
    ) -> "RavenLibraryIdentitySettings":
        resolved_site = (site if site is not None else os.getenv("RAVEN_CHAT_SITE", "")).strip()
        if not resolved_site:
            raise RuntimeError("RAVEN_CHAT_SITE must be configured for library identity resolution")
        return cls(
            identity_url=_identity_url(os.getenv("RAVEN_LIBRARY_IDENTITY_URL", "")),
            site=resolved_site,
            service_auth_settings=(
                service_auth_settings
                if service_auth_settings is not None
                else ServiceAuthSettings.from_environment()
            ),
            # Deliberately the *same* variable the job callback client uses, so
            # the two outbound clients can never disagree about which Host the
            # bridge expects to see inside a signature.
            bridge_host=_bridge_host(os.getenv("RAVEN_BRIDGE_CALLBACK_HOST", "")),
            request_timeout_seconds=_positive_seconds(
                "RAVEN_LIBRARY_IDENTITY_TIMEOUT_SECONDS", "3.0", maximum=15.0
            ),
            cache_seconds=_cache_seconds(os.getenv("RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS", "30")),
        )


class RavenLibraryIdentityClient:
    """One signed POST to the bridge's whitelisted identity method, cached."""

    def __init__(
        self,
        settings: RavenLibraryIdentitySettings,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = client is None
        # ``follow_redirects=False`` is load bearing, not a default: an RFC
        # 9421 signature covers the request target, so a 308 to a normalised
        # path arrives at the bridge with a signature over the *old* target and
        # fails verification.  A redirect is a configuration error; surface it.
        self._client = client or httpx.Client(follow_redirects=False)
        self._cache = _EvidenceCache(
            ttl_seconds=settings.cache_seconds, max_entries=_MAX_CACHE_ENTRIES
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        cached = self._cache.get(owner_user_id)
        if cached is not None:
            return cached
        evidence = self.fetch_fresh(owner_user_id)
        # Only a positive, well-shaped response is cached.  Nothing reaches
        # here on denial or failure, so neither can be served from cache.
        self._cache.put(owner_user_id, evidence)
        return evidence

    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        """One live signed read; never consult a prior positive TTL entry."""
        return _evidence(self._post({"owner_user_id": owner_user_id, "lms_access_contract": LMS_ACCESS_CONTRACT}), owner=owner_user_id)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        """Live native-read ACL; a cached course grant never authorizes lesson text."""
        native_lms_name(course)
        if not isinstance(lessons, tuple) or not 1 <= len(lessons) <= 100 or tuple(sorted(set(lessons))) != lessons:
            raise LibraryIdentityUnavailable("native LMS lesson request is invalid")
        for lesson in lessons:
            native_lms_name(lesson)
        url = urlsplit(self._settings.identity_url)._replace(path=LMS_LESSON_AUTHORIZATION_PATH).geturl()
        payload = self._post({"owner_user_id": owner_user_id, "course": course,
                              "lessons": list(lessons), "contract_version": LMS_ACCESS_CONTRACT}, url=url)
        if (set(payload) != {"owner_user_id", "course", "allowed_lessons", "contract_version", "checked_at"}
                or payload.get("owner_user_id") != owner_user_id or payload.get("course") != course
                or payload.get("contract_version") != LMS_ACCESS_CONTRACT):
            raise LibraryIdentityUnavailable("native LMS lesson response is invalid")
        allowed = payload["allowed_lessons"]
        if (not isinstance(allowed, list) or any(not isinstance(name, str) for name in allowed)
                or allowed != sorted(set(allowed)) or not set(allowed) <= set(lessons)):
            raise LibraryIdentityUnavailable("native LMS lesson response is invalid")
        try:
            checked_at = datetime.fromisoformat(payload["checked_at"].replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - checked_at).total_seconds()
            if checked_at.utcoffset() is None or not -30 <= age <= 60:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise LibraryIdentityUnavailable("native LMS lesson response is invalid") from None
        return frozenset(allowed)

    def _post(self, payload: dict[str, Any], *, url: str | None = None) -> dict[str, Any]:
        url = url or self._settings.identity_url
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            response = self._client.post(
                url,
                headers=self._headers(url=url, payload=payload, body=body),
                content=body,
                timeout=httpx.Timeout(
                    self._settings.request_timeout_seconds,
                    connect=self._settings.connect_timeout_seconds,
                ),
            )
        except httpx.HTTPError as error:
            raise LibraryIdentityUnavailable("library identity source is unavailable") from error
        status = response.status_code
        if status in {401, 403}:
            # The bridge refused the *principal*, which is an authorization
            # answer rather than an outage.
            raise LibraryIdentityDenied("library identity evidence was refused")
        if not 200 <= status < 300:
            # Everything else -- a redirect that would invalidate the
            # signature, a 404 from a bridge without the method deployed, 429,
            # or any 5xx -- is an unresolved identity, and an unresolved
            # identity denies.
            raise LibraryIdentityUnavailable("library identity source is unavailable")
        try:
            parsed = response.json()
        except ValueError as error:
            raise LibraryIdentityUnavailable("library identity source is invalid") from error
        result = (
            parsed.get("message")
            if isinstance(parsed, dict) and isinstance(parsed.get("message"), dict)
            else parsed
        )
        if not isinstance(result, dict):
            raise LibraryIdentityUnavailable("library identity source is invalid")
        return result

    def _headers(self, *, url: str, payload: dict[str, Any], body: bytes) -> dict[str, str]:
        auth = self._settings.service_auth_settings
        if auth is not None and auth.mode == "signed":
            owner = payload.get("owner_user_id")
            if not isinstance(owner, str) or not owner:
                raise LibraryIdentityDenied("library identity routing claim is invalid")
            try:
                return sign_service_request(
                    settings=auth,
                    # The existing outbound read purpose and keyring.  Identity
                    # resolution has no channel, so the channel routing claim
                    # is absent -- the signature still covers the body, so the
                    # owner the request speaks for is bound either way.
                    purpose=ServicePurpose.NATIVE_READ,
                    site=self._settings.site,
                    method="POST",
                    transport_url=url,
                    body=body,
                    owner_user_id=owner,
                    channel_id=None,
                    effective_authority=self._settings.bridge_host,
                )
            except (ServiceAuthConfigurationError, ServiceAuthError) as error:
                raise LibraryIdentityUnavailable("library identity signing is unavailable") from error
        if not legacy_development_mode_enabled():
            raise LibraryIdentityUnavailable("library identity signing is not configured")
        headers = {"content-type": "application/json"}
        if self._settings.bridge_host is not None:
            headers["Host"] = self._settings.bridge_host
        return headers


class _EvidenceCache:
    """Bounded, monotonic, positive-only identity evidence cache."""

    def __init__(self, *, ttl_seconds: float, max_entries: int) -> None:
        self._ttl = max(float(ttl_seconds), 0.0)
        self._max = max(int(max_entries), 1)
        self._lock = Lock()
        self._entries: "OrderedDict[str, tuple[float, LibraryIdentityEvidence]]" = OrderedDict()

    def get(self, key: str) -> LibraryIdentityEvidence | None:
        if self._ttl <= 0.0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, evidence = entry
            # A monotonic deadline: a system clock change cannot extend a
            # grant, and an expired entry is dropped rather than reused.
            if expires_at <= monotonic():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return evidence

    def put(self, key: str, evidence: LibraryIdentityEvidence) -> None:
        if self._ttl <= 0.0:
            return
        with self._lock:
            self._entries[key] = (monotonic() + self._ttl, evidence)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)


class RavenLibraryIdentityResolver:
    """Build an actor from Raven-supplied evidence plus our own catalogue."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        identity_client: StudentIdentityPort | None = None,
        require_student_record: bool | None = None,
    ) -> None:
        if identity_client is not None and not isinstance(identity_client, StudentIdentityPort):
            raise TypeError("identity_client must implement StudentIdentityPort")
        self._session_factory = session_factory
        # Capacity review 2026-11-09 (D1): the catalogue schema changes only
        # with a migration, which restarts the process, so one successful
        # check serves the process (it was three information_schema reads per
        # question).  A failed check is never remembered.
        self._schema_verified = False
        self._require_student_record = (
            library_student_record_required_from_environment()
            if require_student_record is None else require_student_record
        )
        # Composed eagerly from the environment when no client is injected, so
        # a misconfigured deployment fails while it is starting rather than on
        # a student's first request.
        self._identity_client: StudentIdentityPort = (
            identity_client
            if identity_client is not None
            else RavenLibraryIdentityClient(RavenLibraryIdentitySettings.from_environment())
        )

    def resolve(self, *, owner_user_id: str) -> LibraryActor:
        return self._resolve(owner_user_id=owner_user_id, fetch=self._identity_client.fetch)

    def resolve_fresh(self, *, owner_user_id: str) -> LibraryActor:
        return self._resolve(owner_user_id=owner_user_id, fetch=self._identity_client.fetch_fresh)

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        return self._identity_client.authorize_lms_lessons(
            owner_user_id=_owner(owner_user_id), course=course, lessons=lessons
        )

    def _resolve(self, *, owner_user_id: str, fetch: Callable[[str], LibraryIdentityEvidence]) -> LibraryActor:
        owner = _owner(owner_user_id)
        evidence = fetch(owner)
        if not isinstance(evidence, LibraryIdentityEvidence):
            raise LibraryIdentityUnavailable("library identity source is invalid")
        if evidence.owner_user_id != owner or not evidence.enabled:
            raise LibraryIdentityDenied("library identity is not enabled")
        if (
            _MODERATOR_ROLE not in evidence.roles
            and _STUDENT_ROLES & evidence.roles
            and self._require_student_record
            and evidence.has_student_record is not True
        ):
            raise LibraryIdentityDenied("library student record is unavailable")
        try:
            with self._session_factory() as session:
                if not self._schema_verified:
                    self._verify_schema(session)
                    self._schema_verified = True
                if _MODERATOR_ROLE in evidence.roles:
                    return LibraryActor(
                        owner_user_id=owner,
                        roles=frozenset({"moderator"}),
                        allowed_course_refs=frozenset(self._all_imported_course_refs(session)),
                        identity_epoch=evidence.identity_epoch,
                    )
                if not _STUDENT_ROLES & evidence.roles:
                    raise LibraryIdentityDenied("library student role is unavailable")
                if not evidence.course_source_ids and not evidence.lms_course_ids:
                    raise LibraryIdentityDenied("library enrollment is unavailable")
                refs: set[str] = set()
                linked_lms_refs: set[str] = set()
                if evidence.course_source_ids:
                    # A programme course only means something inside its
                    # programme, so a missing programme is still invalid
                    # evidence; an LMS-only student needs none.
                    program = _component(evidence.program, "program")
                    refs, linked_lms_refs = self._allowed_course_refs(
                        session, program=program, course_source_ids=evidence.course_source_ids
                    )
                # Both LMS sources -- the links on the programme course nodes
                # and the LMS enrolments -- are granted only through one
                # lookup of the canonical LMS course nodes (ق-W), so a link
                # can never grant a ref that has no canonical node, or one
                # whose node breaks the canonical rule.
                refs |= self._canonical_lms_course_refs(
                    session,
                    wanted=linked_lms_refs | _lms_enrolled_refs(evidence.lms_course_ids),
                )
                if not refs:
                    raise LibraryIdentityDenied("library course access is unavailable")
                return LibraryActor(
                    owner_user_id=owner,
                    roles=frozenset(),
                    allowed_course_refs=frozenset(refs),
                    identity_epoch=evidence.identity_epoch,
                )
        except (LibraryIdentityDenied, LibraryIdentityUnavailable):
            raise
        except (LibraryError, SQLAlchemyError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise LibraryIdentityUnavailable("library identity source is unavailable") from error

    def _verify_schema(self, session: Any) -> None:
        rows = _all(
            session,
            "SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'rag_library_nodes'",
            {},
        )
        observed: dict[str, set[str]] = {}
        for row in rows:
            table_name = row.get("table_name")
            column_name = row.get("column_name")
            if isinstance(table_name, str) and isinstance(column_name, str):
                observed.setdefault(table_name, set()).add(column_name)
        if any(
            not columns <= observed.get(table, set())
            for table, columns in _OWNED_IDENTITY_COLUMNS.items()
        ):
            raise LibraryIdentityUnavailable("library catalogue schema is unavailable")

    @staticmethod
    def _allowed_course_refs(
        session: Any, *, program: str, course_source_ids: frozenset[str]
    ) -> tuple[set[str], set[str]]:
        """The programme course refs, and the LMS refs those nodes link to.

        The linked LMS refs are *candidates*: ``resolve`` grants one only once
        its canonical LMS course node is found and verified.  An enrolled
        course with no node is skipped (F1); one with several nodes denies.
        """

        enrolled_course_ids = {
            _component(value, "course") for value in course_source_ids
        }
        if not enrolled_course_ids:
            return set(), set()
        names = {f"course_{index}": value for index, value in enumerate(sorted(enrolled_course_ids))}
        placeholders = ", ".join(f":{name}" for name in names)
        rows = _all(
            session,
            "SELECT course_ref, source_context, course_source_id, study_level, semester_ref, "
            "lms_course_ref "
            "FROM rag_library_nodes WHERE kind = 'course' AND source_context = :program "
            f"AND course_source_id IN ({placeholders})",
            {**names, "program": program},
        )
        matched: dict[str, list[str]] = {course_id: [] for course_id in enrolled_course_ids}
        # The LMS Course each programme course is linked to (ق-W): content
        # bound once to the LMS Course is that programme course's content too.
        linked_lms_refs: set[str] = set()
        for row in rows:
            source_course_id = row.get("course_source_id")
            course_ref = row.get("course_ref")
            if not isinstance(source_course_id, str) or source_course_id not in matched:
                raise LibraryIdentityUnavailable("library curriculum source is invalid")
            try:
                level = _study_level(row.get("study_level"))
                semester = _component(row.get("semester_ref"), "curriculum semester")
                expected_ref = canonical_course_ref(program, level, semester, source_course_id)
            except LibraryConflict as error:
                raise LibraryIdentityUnavailable("library curriculum source is invalid") from error
            if not isinstance(course_ref, str) or course_ref != expected_ref:
                raise LibraryIdentityUnavailable("library curriculum source is invalid")
            linked = row.get("lms_course_ref")
            if linked is not None:
                if not is_lms_course_ref(linked):
                    raise LibraryIdentityUnavailable("library curriculum source is invalid")
                linked_lms_refs.add(linked)
            matched[source_course_id].append(course_ref)
        # Decision F1 (T17 §9-a, 2026-10-12; it settles the open T5 question):
        # a programme course with no node grants nothing and denies nothing,
        # like an LMS Course with no node -- it simply has no library content
        # yet.  Denying the whole identity for it also withheld the LMS
        # courses, and every real student has a Program Enrollment.  Nothing
        # is widened: a ref is granted only from exactly one verified node.  A
        # course with several nodes is an ambiguous catalogue and still denies
        # the whole identity; ``resolve`` still denies an empty union.
        if any(len(refs) > 1 for refs in matched.values()):
            raise LibraryIdentityDenied("library curriculum access is unavailable")
        skipped = sum(1 for refs in matched.values() if not refs)
        if skipped:
            # A count under a fixed message: never the owner, the programme or
            # a course identifier.  DEBUG, not INFO: ``resolve`` is not cached
            # and runs on every library request and answer job, and while the
            # catalogue is incomplete almost every student hits this branch,
            # so an INFO line here would be one line per request.
            logger.debug("library_identity_unimported_programme_courses_skipped count=%d", skipped)
        return {refs[0] for refs in matched.values() if refs}, linked_lms_refs

    @staticmethod
    def _canonical_lms_course_refs(session: Any, *, wanted: set[str]) -> set[str]:
        """The ``wanted`` LMS course refs whose canonical node exists here.

        ``wanted`` holds the refs of the enrolled LMS Courses and the refs the
        student's programme course nodes are linked to.  A ref with no node
        grants nothing and denies nothing: the course simply has no library
        content yet.  A row that contradicts the canonical rule (ق-W:
        ``kind='course'``, ``source_system='lms'``, ``course_ref`` equals
        ``lms_course_ref`` equals ``canonical_lms_course_ref(source_id)``) is
        a broken catalogue, not a missing one, and fails closed.
        """

        if not wanted:
            return set()
        names = {f"lms_{index}": value for index, value in enumerate(sorted(wanted))}
        placeholders = ", ".join(f":{name}" for name in names)
        rows = _all(
            session,
            "SELECT course_ref, source_id, lms_course_ref FROM rag_library_nodes "
            "WHERE kind = 'course' AND source_system = :source_system "
            f"AND lms_course_ref IN ({placeholders})",
            {**names, "source_system": _LMS_SOURCE_SYSTEM},
        )
        granted: set[str] = set()
        for row in rows:
            lms_ref = row.get("lms_course_ref")
            source_id = row.get("source_id")
            try:
                canonical = canonical_lms_course_ref(source_id) if isinstance(source_id, str) else None
            except LibraryConflict:
                canonical = None
            if (
                not isinstance(lms_ref, str)
                or lms_ref not in wanted
                or canonical != lms_ref
                or row.get("course_ref") != lms_ref
            ):
                raise LibraryIdentityUnavailable("library LMS catalogue source is invalid")
            granted.add(lms_ref)
        return granted

    @staticmethod
    def _all_imported_course_refs(session: Any) -> set[str]:
        rows = _all(
            session,
            "SELECT DISTINCT course_ref FROM rag_library_nodes "
            "WHERE kind = 'course' AND course_ref IS NOT NULL",
            {},
        )
        return {
            value
            for row in rows
            if isinstance((value := row.get("course_ref")), str) and value
        }


def _evidence(payload: dict[str, Any], *, owner: str) -> LibraryIdentityEvidence:
    """Parse exactly the declared contract, strictly, and deny anything else.

    Unknown keys are *ignored* rather than fatal.  Several response validators
    in this system discard a whole payload on any extra key, which freezes
    those bodies: a bridge that adds a field makes the UI render nothing with
    no error.  Repeating that pattern on an authorization input would turn an
    additive, backwards-compatible bridge release into a library-wide outage.
    Every key that is *used* is type-checked and bounded.
    """

    if payload.get("lms_access_contract") != LMS_ACCESS_CONTRACT:
        raise LibraryIdentityUnavailable("library identity access contract is invalid")
    owner_value = payload.get("owner_user_id")
    enabled = payload.get("enabled")
    raw_roles = payload.get("roles")
    program = payload.get("program")
    raw_courses = payload.get("course_source_ids")
    has_student_record = payload.get("has_student_record")
    if "has_student_record" in payload and not isinstance(has_student_record, bool):
        raise LibraryIdentityUnavailable("library identity source is invalid")
    # A bridge older than T5 sends no ``lms_course_ids``: no LMS enrolment.
    # A bridge that sends the key is held to the contract, ``null`` included.
    lms_courses = (
        _lms_course_ids(payload["lms_course_ids"]) if "lms_course_ids" in payload else frozenset()
    )
    if (
        not isinstance(enabled, bool)
        or not isinstance(raw_roles, list)
        or len(raw_roles) > _MAX_ROLES
        or not isinstance(raw_courses, list)
        or len(raw_courses) > _MAX_COURSES
        or (program is not None and not isinstance(program, str))
    ):
        raise LibraryIdentityUnavailable("library identity source is invalid")
    # Everything received over HTTP passes the stored-identity shape validator.
    # The response's own owner value is validated too, not just compared: the
    # dropped foreign key used to be the last structural check on an identity,
    # and this is now that check.
    if not isinstance(owner_value, str) or _owner(owner_value) != owner:
        raise LibraryIdentityDenied("library identity is invalid")
    roles = frozenset(_role(value) for value in raw_roles)
    courses = frozenset(_component(value, "course") for value in raw_courses)
    return LibraryIdentityEvidence(
        owner_user_id=owner,
        enabled=enabled,
        roles=roles,
        program=program,
        course_source_ids=courses,
        lms_course_ids=lms_courses,
        has_student_record=has_student_record,
    )


def _lms_enrolled_refs(lms_course_ids: frozenset[str]) -> set[str]:
    """``canonical_lms_course_ref`` of every enrolled LMS Course name."""

    try:
        return {canonical_lms_course_ref(name) for name in lms_course_ids}
    except LibraryConflict as error:
        raise LibraryIdentityUnavailable("library LMS enrolment source is invalid") from error


def _lms_course_ids(value: Any) -> frozenset[str]:
    """``LmsIdentityExtension.lms_course_ids``, mirrored (see the constants)."""

    if not isinstance(value, list) or len(value) > _MAX_LMS_COURSE_IDS:
        raise LibraryIdentityUnavailable("library LMS enrolment source is invalid")
    for item in value:
        if (
            not isinstance(item, str)
            or not 1 <= len(item) <= _MAX_LMS_NAME_LENGTH
            or _LMS_NAME.fullmatch(item) is None
        ):
            raise LibraryIdentityUnavailable("library LMS enrolment source is invalid")
    names = frozenset(value)
    if len(names) != len(value):
        raise LibraryIdentityUnavailable("library LMS enrolment source is invalid")
    return names


def _all(session: Any, statement: str, values: dict[str, Any]) -> list[dict[str, Any]]:
    result = session.execute(text(statement), values)
    mappings = result.mappings() if hasattr(result, "mappings") else result
    return [dict(row) for row in mappings.all()]


def _owner(value: str) -> str:
    """Apply the one stored-identity shape rule, and deny on any violation.

    ``scr.DB.validation.validate_access_user_id`` is the single definition of
    that rule.  It rejects leading or trailing whitespace because the stored
    column is ``utf8mb4_unicode_ci``, whose comparison ignores trailing
    spaces: ``"student "`` and ``"student"`` are one identity to every index
    and ``WHERE`` clause and two different strings to Python, so an
    owner-scoped query and an owner-scoped unique constraint could disagree
    about who owns a row.
    """

    try:
        return validate_access_user_id(value)
    except ValueError as error:
        raise LibraryIdentityDenied("library identity is invalid") from error


def _role(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 140:
        raise LibraryIdentityUnavailable("library role source is invalid")
    if any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in value):
        raise LibraryIdentityUnavailable("library role source is invalid")
    return value


def _string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 255:
        raise LibraryIdentityUnavailable(f"library {field_name} source is invalid")
    return value


def _component(value: Any, field_name: str) -> str:
    result = _string(value, field_name)
    if any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in result):
        raise LibraryIdentityUnavailable(f"library {field_name} source is invalid")
    return result


def _study_level(value: Any) -> int:
    if isinstance(value, bool):
        raise LibraryIdentityUnavailable("library study level source is invalid")
    try:
        level = int(value)
    except (TypeError, ValueError) as error:
        raise LibraryIdentityUnavailable("library study level source is invalid") from error
    if not 1 <= level <= 5 or str(level) != str(value).strip():
        raise LibraryIdentityUnavailable("library study level source is invalid")
    return level


def _identity_url(value: str) -> str:
    """Pin the signed transport target, and refuse anything else.

    The path has to be exactly the whitelisted bridge method: an RFC 9421
    signature covers the request target, so a near-miss is a signature failure
    at request time.  Checking it here makes it a startup error instead.
    """

    candidate = value.strip()
    parsed = urlsplit(candidate)
    if (
        not candidate
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
        or parsed.path != LIBRARY_IDENTITY_METHOD_PATH
    ):
        raise RuntimeError(
            "RAVEN_LIBRARY_IDENTITY_URL must name the whitelisted bridge identity method"
        )
    # Mirrors the callback client's transport rule: TLS everywhere except the
    # one private same-host Compose service.
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname == "raven-bridge"):
        raise RuntimeError(
            "RAVEN_LIBRARY_IDENTITY_URL must be HTTPS or the private raven-bridge service"
        )
    return candidate


def _bridge_host(value: str) -> str | None:
    candidate = value.strip()
    if not candidate:
        return None
    parsed = urlsplit("//" + candidate)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(character.isspace() or ord(character) < 32 for character in candidate)
    ):
        raise RuntimeError("RAVEN_BRIDGE_CALLBACK_HOST is invalid")
    try:
        _ = parsed.port
    except ValueError:
        raise RuntimeError("RAVEN_BRIDGE_CALLBACK_HOST is invalid") from None
    return candidate


def _positive_seconds(name: str, default: str, *, maximum: float) -> float:
    raw = os.getenv(name, default).strip() or default
    try:
        parsed = float(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be a positive number of seconds") from error
    if not 0.0 < parsed <= maximum:
        raise RuntimeError(f"{name} must be greater than 0 and at most {maximum}")
    return parsed


def _cache_seconds(value: str) -> float:
    raw = value.strip() or "30"
    try:
        parsed = float(raw)
    except ValueError as error:
        raise RuntimeError(
            "RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS must be a number of seconds"
        ) from error
    # An unbounded TTL would let a revoked identity resolve indefinitely; 0
    # disables caching and pays a round trip per request instead.
    if not 0.0 <= parsed <= 300.0:
        raise RuntimeError("RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS must be between 0 and 300")
    return parsed


# Every name a signed production library deployment must set explicitly.  The
# service-auth defaults (mode ``signed``, environment ``production``) are not
# accepted as a substitute: the library is mounted only by an explicit choice.
_PRODUCTION_SERVICE_AUTH_SETTINGS = (
    "RAVEN_SERVICE_AUTH_MODE",
    "RAVEN_SERVICE_AUTH_AUTHORITY",
    "RAVEN_SERVICE_AUTH_KEYRING_FILE",
    "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL",
)
#: How the library reaches Raven/Frappe, per ``RAVEN_INTEGRATION_MODE``.  The
#: composition root names the mode; this module never reads that variable.
#: ``legacy_bridge``: the deleted bridge app's callback and identity method.
#: ``rest`` (WS4): the standard Frappe REST API, whose settings are declared in
#: ``scr/integrations/frappe_rest/settings.py`` (named here, not imported: the
#: ``library`` slice does not import the ``raven`` adapters).
LibraryIntegrationMode = Literal["legacy_bridge", "rest"]
_PRODUCTION_INTEGRATION_SETTINGS: dict[str, tuple[str, ...]] = {
    "legacy_bridge": ("RAVEN_BRIDGE_CALLBACK_URL", "RAVEN_LIBRARY_IDENTITY_URL"),
    "rest": (
        "FRAPPE_REST_BASE_URL",
        "FRAPPE_REST_ASSISTANT_KEY_FILE",
        "FRAPPE_REST_SERVICE_KEY_FILE",
        "FRAPPE_REST_ASSISTANT_USER",
    ),
}
#: The outbound URLs a production library deployment must reach over HTTPS.
_PRODUCTION_HTTPS_SETTINGS: dict[str, tuple[str, ...]] = {
    "legacy_bridge": ("RAVEN_BRIDGE_CALLBACK_URL", "RAVEN_LIBRARY_IDENTITY_URL"),
    "rest": ("FRAPPE_REST_BASE_URL",),
}


#: Named, not imported: ``scr/integrations/dev_identity.py`` imports this module.
_DEV_IDENTITY_SOURCE_ENV = "LIBRARY_IDENTITY_SOURCE"


def require_library_deployment_environment(*, integration_mode: LibraryIntegrationMode = "legacy_bridge") -> str:
    """Refuse a library runtime outside an isolated or signed production deployment.

    The one gate shared by the API (``initialize_isolated_library_runtime``)
    and the dispatcher (``compose_native_library_context``), so the two
    processes can never disagree about where the library may mount.

    ``isolated`` is accepted exactly as before.  ``production`` is accepted
    only with every guarantee the isolated stack gets from its own transport,
    stated here instead of assumed: explicit signed service auth, no
    same-host plain-HTTP allowance, and HTTPS for both outbound bridge calls
    (the result callback and the identity method).  ``development`` is
    accepted only with ``LIBRARY_IDENTITY_SOURCE=dev_static`` (the local
    backend); any other value is refused.  No value is ever echoed into the message.

    ``integration_mode="rest"`` (WS4, chosen by the composition root) asks for
    the Frappe REST settings (``FRAPPE_REST_*``, HTTPS base URL) instead of the
    bridge callback and identity URLs; nothing else changes.
    """

    environment = os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower()
    if environment == "isolated":
        return environment
    if environment == "development" and os.getenv(_DEV_IDENTITY_SOURCE_ENV, "").strip() == "dev_static":
        # The local backend (tools/dev/local_backend.py, 2026-11-01): no
        # Frappe, identities from a local file.  dev_static itself refuses
        # any environment but isolated/development (scr/integrations/dev_identity.py).
        return environment
    if environment != "production":
        raise RuntimeError(
            "RAG library runtime is limited to an explicitly isolated or signed production deployment"
        )
    if integration_mode not in _PRODUCTION_INTEGRATION_SETTINGS:
        raise RuntimeError("RAG library runtime needs a known Raven integration mode")
    required = (*_PRODUCTION_SERVICE_AUTH_SETTINGS, *_PRODUCTION_INTEGRATION_SETTINGS[integration_mode])
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError(
            "RAG library runtime in production requires " + ", ".join(missing)
        )
    if declared_service_auth_mode() != "signed":
        raise RuntimeError("RAG library runtime in production requires RAVEN_SERVICE_AUTH_MODE=signed")
    # Stricter than the service-auth parser, which reads anything but "true"
    # as off: in production only an absent value or the literal "false" is
    # accepted, so a typo can never be mistaken for a decision.
    allow_http = os.getenv("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", "").strip().lower()
    if allow_http not in {"", "false"}:
        raise RuntimeError(
            "RAG library runtime in production refuses RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP"
        )
    for name in _PRODUCTION_HTTPS_SETTINGS[integration_mode]:
        parsed = urlsplit(os.getenv(name, "").strip())
        # The private ``http://raven-bridge`` exception both clients allow is
        # an isolated-stack transport; production has no such service.
        if parsed.scheme != "https" or not parsed.hostname:
            raise RuntimeError(f"RAG library runtime in production requires an HTTPS {name}")
    return environment


def initialize_isolated_library_runtime(
    app: Any,
    *,
    identity_client_factory: Callable[[], StudentIdentityPort] | None = None,
    integration_mode: LibraryIntegrationMode = "legacy_bridge",
) -> IsolatedLibraryRuntime | None:
    """Install library ports only for an explicit isolated or signed production deployment.

    The ordinary Raven app continues without a library runtime unless this
    dedicated flag and original-store root are configured.  That avoids a
    partial mount accidentally writing to an unspecified local path, or
    mounting a library whose identity source was never configured.

    ``identity_client_factory`` (WS1) is the composition root's identity
    client when ``RAVEN_INTEGRATION_MODE=rest``; it is called only once the
    runtime is known to be mounted.  ``None`` keeps the bridge client.
    ``integration_mode`` selects which production settings the deployment gate
    requires (``require_library_deployment_environment``).
    """

    # One shared parse with the dispatcher's composition path, so the API and
    # the job service can never disagree about whether the library is mounted.
    if not library_runtime_enabled_from_environment():
        app.state.rag_library_runtime = None
        return None
    if integration_mode == "rest":
        require_library_deployment_environment(integration_mode="rest")
    else:
        require_library_deployment_environment()
    root_value = os.getenv("RAVEN_LIBRARY_ORIGINAL_ROOT", "").strip()
    root = Path(root_value)
    if not root_value or not root.is_absolute() or not root.is_dir():
        raise RuntimeError("RAVEN_LIBRARY_ORIGINAL_ROOT must name an existing absolute directory")
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    if not callable(session_factory):
        raise RuntimeError("RAG library requires the configured isolated database session factory")
    settings = getattr(app.state, "raven_chat_settings", None)
    identity_client = (
        identity_client_factory()
        if identity_client_factory is not None
        else RavenLibraryIdentityClient(
            RavenLibraryIdentitySettings.from_environment(
                service_auth_settings=getattr(app.state, "raven_service_auth_settings", None),
                site=getattr(settings, "site", None),
            )
        )
    )
    account_epoch_resolver = None
    if integration_mode == "rest":
        from functools import partial
        from scr.integrations.frappe_rest.composition import raven_integration_for
        from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
        account_epoch_resolver = partial(job_identity_epoch, raven_integration_for(app).admission_identity_client())
    runtime = IsolatedLibraryRuntime(
        session_factory=session_factory,
        identity_resolver=RavenLibraryIdentityResolver(
            session_factory, identity_client=identity_client
        ),
        original_store=LibraryOriginalStore(root),
        site=getattr(settings, "site", None),
        account_epoch_resolver=account_epoch_resolver,
    )
    app.state.rag_library_identity_client = identity_client
    app.state.rag_library_runtime = runtime
    return runtime
