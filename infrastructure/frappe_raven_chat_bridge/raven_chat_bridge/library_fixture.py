"""Fail-closed, isolated-only catalog fixture for the six-student library gate.

This is deliberately a *test catalog*, not an LMS installation.  It creates
only missing custom DocTypes that the verified library identity resolver reads;
it never changes an existing DocType, authentication policy, or bridge policy.
The caller must separately create marker users and Raven memberships through
Frappe APIs once the local rollout is approved.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Iterator

try:  # The module is imported by Frappe in the isolated Bench only.
    import frappe
except ModuleNotFoundError:  # pragma: no cover - exercised with a facade in unit tests
    frappe = None  # type: ignore[assignment]


FIXTURE_SITE = "raven.localhost"
FIXTURE_MARKER = "RAG library isolated test catalog"
FIXTURE_OPT_IN = "RAVEN_LIBRARY_BENCH_FIXTURE"
FIXTURE_OPT_IN_VALUE = "isolated-marker"
FIXTURE_MODULE = "Raven Chat Bridge"


class LibraryFixtureError(RuntimeError):
    """The isolated fixture preconditions are not met."""


@dataclass(frozen=True, slots=True)
class CatalogProvisionResult:
    """Only names created in this invocation; use them for exact teardown."""

    created_doctypes: tuple[str, ...]


# The resolver reads these fields directly.  Keep the DocTypes minimal and
# custom: this is a local test catalog, never an ERPNext/Education substitute.
_CATALOG_DOCTYPES: tuple[dict[str, Any], ...] = (
    {
        "name": "Program Enrollment Course",
        "istable": 1,
        "fields": (
            {"fieldname": "course", "label": "Course", "fieldtype": "Data", "reqd": 1},
        ),
    },
    {
        "name": "Student",
        "fields": (
            {"fieldname": "user", "label": "User", "fieldtype": "Link", "options": "User", "reqd": 1, "unique": 1},
            {"fieldname": "student_email_id", "label": "Student email", "fieldtype": "Data", "reqd": 1},
        ),
    },
    {
        "name": "Program Enrollment",
        "is_submittable": 1,
        "fields": (
            {"fieldname": "student", "label": "Student", "fieldtype": "Link", "options": "Student", "reqd": 1},
            {"fieldname": "program", "label": "Program", "fieldtype": "Data", "reqd": 1},
            {"fieldname": "enrollment_date", "label": "Enrollment date", "fieldtype": "Date"},
            {"fieldname": "courses", "label": "Courses", "fieldtype": "Table", "options": "Program Enrollment Course"},
        ),
    },
)


def _require_isolated_fixture() -> Any:
    if frappe is None:
        raise LibraryFixtureError("Frappe is unavailable")
    if os.getenv(FIXTURE_OPT_IN) != FIXTURE_OPT_IN_VALUE:
        raise LibraryFixtureError("isolated fixture opt-in is required")
    site = getattr(getattr(frappe, "local", None), "site", None)
    if site != FIXTURE_SITE:
        raise LibraryFixtureError("fixture is limited to the isolated Raven site")
    return frappe


def _fixture_doctype_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Return a custom DocType definition with an auditable fixture marker."""

    return {
        "doctype": "DocType",
        "name": spec["name"],
        "module": FIXTURE_MODULE,
        "custom": 1,
        "description": FIXTURE_MARKER,
        "istable": spec.get("istable", 0),
        "is_submittable": spec.get("is_submittable", 0),
        "fields": list(spec["fields"]),
        "permissions": [],
    }


def _is_owned_fixture_doctype(document: Any) -> bool:
    return (
        bool(getattr(document, "custom", False))
        and getattr(document, "module", None) == FIXTURE_MODULE
        and getattr(document, "description", None) == FIXTURE_MARKER
    )


def provision_catalog_doctypes() -> CatalogProvisionResult:
    """Create the missing resolver catalog schema and never overwrite a schema.

    The return value includes only records inserted by this invocation.  An
    existing real or unknown DocType is a hard failure, even if field names
    appear compatible, so a later LMS installation cannot be silently altered.
    """

    api = _require_isolated_fixture()
    # Validate the complete catalog before creating anything.  A late name
    # collision must never leave a partial schema behind for cleanup to guess.
    missing: list[dict[str, Any]] = []
    for spec in _CATALOG_DOCTYPES:
        name = spec["name"]
        if not api.db.exists("DocType", name):
            missing.append(spec)
            continue
        existing = api.get_doc("DocType", name)
        if not _is_owned_fixture_doctype(existing):
            raise LibraryFixtureError(f"refusing existing non-fixture DocType: {name}")

    created: list[str] = []
    for spec in missing:
        api.get_doc(_fixture_doctype_spec(spec)).insert(ignore_permissions=True)
        created.append(spec["name"])
    if created:
        api.db.commit()
    return CatalogProvisionResult(created_doctypes=tuple(created))

COHORT_SIZE = 6
COHORT_USER_PREFIX = "rag-library-cohort-20261001-student"
COHORT_MODERATOR = "rag-library-cohort-20261001-moderator@example.invalid"
COHORT_PROGRAM = "rag-library-fixture-program"
COHORT_COURSE = "rag-library-fixture-course"


@dataclass(frozen=True, slots=True)
class CohortMember:
    """One deterministic, local-only fixture identity and its catalog records."""

    user_id: str
    student_id: str
    enrollment_id: str
    program: str
    course: str
    channel_id: str
    assistant_bot_name: str
    assistant_raven_user: str


@dataclass(frozen=True, slots=True)
class CohortProvisionResult:
    """Exact created/reused marker objects for revalidation and teardown."""

    members: tuple[CohortMember, ...]
    moderator_user_id: str
    created_roles: tuple[str, ...]
    catalog: CatalogProvisionResult


def _cohort_member(number: int, *, channel_id: str = "") -> CohortMember:
    if not 1 <= number <= COHORT_SIZE:
        raise LibraryFixtureError("fixture cohort number is invalid")
    # 1/2/6 share the target course; 3/4 deliberately use the same course
    # title under distinct program contexts; 5 is enrolled elsewhere.
    if number in {1, 2, 6}:
        program, course = COHORT_PROGRAM, COHORT_COURSE
    elif number == 3:
        program, course = f"{COHORT_PROGRAM}-program-b", COHORT_COURSE
    elif number == 4:
        program, course = f"{COHORT_PROGRAM}-program-c", COHORT_COURSE
    else:
        program, course = COHORT_PROGRAM, f"{COHORT_COURSE}-other"
    token = f"{COHORT_USER_PREFIX}-{number}"
    return CohortMember(
        user_id=f"{token}@example.invalid",
        student_id=f"{token}-student",
        enrollment_id=f"{token}-enrollment",
        program=program,
        course=course,
        channel_id=channel_id,
        assistant_bot_name="",
        assistant_raven_user="",
    )


def _is_fixture_user(document: Any, expected_user_id: str) -> bool:
    return (
        getattr(document, "name", None) == expected_user_id
        and getattr(document, "email", None) == expected_user_id
        and getattr(document, "first_name", None) == "RAG Library Fixture"
    )


def _ensure_role(api: Any, role: str, created: list[str]) -> None:
    if api.db.exists("Role", role):
        return
    api.get_doc({"doctype": "Role", "role_name": role, "name": role}).insert(ignore_permissions=True)
    created.append(role)


def _ensure_fixture_user(api: Any, *, user_id: str, roles: tuple[str, ...]) -> None:
    if api.db.exists("User", user_id):
        existing = api.get_doc("User", user_id)
        if not _is_fixture_user(existing, user_id):
            raise LibraryFixtureError("refusing an existing non-fixture user")
        existing_roles = {getattr(row, "role", None) for row in (getattr(existing, "roles", None) or ())}
        missing_roles = tuple(role for role in roles if role not in existing_roles)
        if missing_roles:
            existing.add_roles(*missing_roles)
            existing.save(ignore_permissions=True)
        return
    # The random initial secret is neither logged nor returned.  It permits the
    # Frappe User document to be valid without creating a reusable browser
    # credential or exposing one to this tool's caller.
    document = api.get_doc(
        {
            "doctype": "User",
            "email": user_id,
            "first_name": "RAG Library Fixture",
            "last_name": "Student",
            "enabled": 1,
            "send_welcome_email": 0,
            "new_password": api.generate_hash(length=32),
        }
    )
    document.insert(ignore_permissions=True)
    document.add_roles(*roles)
    document.save(ignore_permissions=True)


def _ensure_student_enrollment(api: Any, *, member: CohortMember) -> tuple[str, str]:
    """Return Frappe-assigned Student/enrollment names for this marker user.

    Custom DocTypes can apply their own autoname policy, so the fixture never
    assumes a caller-proposed ``name`` survived insertion.  It resolves only
    the unique marker user, validates any reused records, and returns the
    actual names required by the identity resolver.
    """

    students = api.get_all(
        "Student",
        filters={"user": member.user_id},
        fields=["name", "user", "student_email_id"],
        limit_page_length=2,
    )
    if len(students) > 1:
        raise LibraryFixtureError("fixture student identity is ambiguous")
    if students:
        student_row = students[0]
        student_name = student_row.get("name")
        if (
            not isinstance(student_name, str)
            or student_row.get("user") != member.user_id
            or student_row.get("student_email_id") != member.user_id
        ):
            raise LibraryFixtureError("existing student is not fixture-owned")
    else:
        student = api.get_doc(
            {
                "doctype": "Student",
                "user": member.user_id,
                "student_email_id": member.user_id,
            }
        ).insert(ignore_permissions=True)
        student_name = getattr(student, "name", None)
        if not isinstance(student_name, str) or not student_name:
            raise LibraryFixtureError("fixture student creation did not return a name")

    enrollments = api.get_all(
        "Program Enrollment",
        filters={"student": student_name, "program": member.program},
        fields=["name", "student", "program"],
        limit_page_length=2,
    )
    if len(enrollments) > 1:
        raise LibraryFixtureError("fixture enrollment is ambiguous")
    if enrollments:
        enrollment_name = enrollments[0].get("name")
        if (
            not isinstance(enrollment_name, str)
            or enrollments[0].get("student") != student_name
            or enrollments[0].get("program") != member.program
        ):
            raise LibraryFixtureError("existing enrollment is not fixture-owned")
    else:
        enrollment = api.get_doc(
            {
                "doctype": "Program Enrollment",
                "student": student_name,
                "program": member.program,
                "courses": [{"course": member.course}],
            }
        )
        enrollment.insert(ignore_permissions=True)
        enrollment.submit()
        enrollment_name = getattr(enrollment, "name", None)
        if not isinstance(enrollment_name, str) or not enrollment_name:
            raise LibraryFixtureError("fixture enrollment creation did not return a name")
    return student_name, enrollment_name


@contextmanager
def _fixture_student_session(api: Any, user_id: str) -> Iterator[None]:
    """Run the existing per-student provisioning contract without leaking identity.

    Fixture setup is the only caller that switches the local Frappe session, and
    it restores the original request state even if Raven provisioning raises.
    It never accepts a client-supplied user or grants a shared bot.
    """

    session = getattr(api, "session", None)
    set_user = getattr(api, "set_user", None)
    if session is None or not callable(set_user):
        raise LibraryFixtureError("Frappe session provisioning is unavailable")
    original_user = getattr(session, "user", None)
    if not isinstance(original_user, str) or not original_user:
        raise LibraryFixtureError("fixture provisioning requires an authenticated local operator")
    original_sid = getattr(session, "sid", _MISSING)
    original_data = getattr(session, "data", _MISSING)
    try:
        set_user(user_id)
        yield
    finally:
        try:
            set_user(original_user)
        finally:
            for name, value in (("sid", original_sid), ("data", original_data)):
                if value is _MISSING:
                    try:
                        delattr(session, name)
                    except AttributeError:
                        pass
                else:
                    setattr(session, name, value)


_MISSING = object()


def _bridge_provisioning():
    """Load the installed bridge provisioning contract only inside Bench."""

    from . import provisioning

    return provisioning


def _provision_student_assistant(api: Any, *, member: CohortMember) -> tuple[str, str, str]:
    """Provision exactly this student's existing bridge bot and native DM."""

    provisioning = _bridge_provisioning()
    with _fixture_student_session(api, member.user_id):
        result = provisioning.ensure_assistant()
    if not isinstance(result, dict):
        raise LibraryFixtureError("student assistant provisioning returned an invalid result")
    bot_name = result.get("bot_name")
    raven_user = result.get("raven_user")
    channel_id = result.get("parent_channel_id")
    expected_bot_name = provisioning._student_bot_name(member.user_id)
    if not all(isinstance(value, str) and value for value in (bot_name, raven_user, channel_id)):
        raise LibraryFixtureError("student assistant provisioning returned incomplete identity")
    if bot_name != expected_bot_name:
        raise LibraryFixtureError("student assistant provisioning returned a non-owner bot")
    return bot_name, raven_user, channel_id


def _assert_student_direct_message(
    api: Any, *, member: CohortMember, bot_name: str, assistant_raven_user: str, channel_id: str
) -> None:
    """Verify the bridge-owned bot and direct-message pair; never create rows here."""

    bot = api.get_doc("Raven Bot", bot_name)
    if getattr(bot, "student_user", None) != member.user_id or getattr(bot, "raven_user", None) != assistant_raven_user:
        raise LibraryFixtureError("fixture assistant is not owned by its student")
    channel = api.get_doc("Raven Channel", channel_id)
    if not getattr(channel, "is_direct_message", False):
        raise LibraryFixtureError("fixture assistant did not create a direct-message channel")
    participants = {getattr(channel, "dm_user_1", None), getattr(channel, "dm_user_2", None)}
    expected_participants = {member.user_id, assistant_raven_user}
    if participants != expected_participants:
        raise LibraryFixtureError("fixture direct-message participants do not match student bot ownership")
    for raven_user in expected_participants:
        if not api.db.exists("Raven Channel Member", {"channel_id": channel_id, "user_id": raven_user}):
            raise LibraryFixtureError("fixture direct-message membership was not created")

def provision_six_student_cohort() -> CohortProvisionResult:
    """Provision six marker students, each with its own bridge-managed bot and DM.

    This uses the same ``ensure_assistant`` path as a real Raven student.  It
    neither trusts client role claims nor inserts raw bot or membership rows.
    """

    api = _require_isolated_fixture()
    catalog = provision_catalog_doctypes()
    created_roles: list[str] = []
    for role in ("Student", "Moderator"):
        _ensure_role(api, role, created_roles)

    _ensure_fixture_user(api, user_id=COHORT_MODERATOR, roles=("Moderator",))

    members: list[CohortMember] = []
    for number in range(1, COHORT_SIZE + 1):
        member = _cohort_member(number)
        # Raven itself creates the student Raven User through ensure_assistant;
        # this fixture never inserts raw Raven identity rows.  It does not
        # grant the ``Raven User`` role either: ensure_assistant grants it and
        # keeps the student a Website User, whereas a role added here would
        # let Frappe promote the student to a System User (Raven 3's role has
        # desk_access), which ensure_assistant refuses as staff.
        _ensure_fixture_user(api, user_id=member.user_id, roles=("Student",))
        student_id, enrollment_id = _ensure_student_enrollment(api, member=member)
        resolved_member = replace(member, student_id=student_id, enrollment_id=enrollment_id)
        bot_name, assistant_raven_user, channel_id = _provision_student_assistant(api, member=resolved_member)
        _assert_student_direct_message(
            api, member=resolved_member, bot_name=bot_name, assistant_raven_user=assistant_raven_user, channel_id=channel_id,
        )
        members.append(
            replace(
                resolved_member,
                channel_id=channel_id,
                assistant_bot_name=bot_name,
                assistant_raven_user=assistant_raven_user,
            )
        )
    api.db.commit()
    return CohortProvisionResult(
        members=tuple(members), moderator_user_id=COHORT_MODERATOR,
        created_roles=tuple(created_roles), catalog=catalog,
    )


def provision_cohort_browser_credentials() -> str:
    """Create local-only login material for exactly the six marked students.

    The manifest lives under the isolated site's private directory, is mode
    0600, and is never returned with credential values.  This is intentionally
    separate from cohort creation so ordinary fixture setup cannot create a
    reusable browser credential.
    """

    api = _require_isolated_fixture()
    result = provision_six_student_cohort()
    rows: list[dict[str, str]] = []
    for member in result.members:
        user = api.get_doc("User", member.user_id)
        if not _is_fixture_user(user, member.user_id):
            raise LibraryFixtureError("refusing non-fixture browser credential")
        password = secrets.token_urlsafe(32)
        user.new_password = password
        user.save(ignore_permissions=True)
        rows.append({"login": member.user_id, "password": password, "channel_id": member.channel_id})
    private_dir = Path(api.get_site_path("private"))
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = private_dir / "rag-library-cohort-browser-credentials.json"
    descriptor, temporary_name = tempfile.mkstemp(prefix=".rag-library-cohort-", dir=private_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"kind": "isolated-rag-library-browser-fixture", "users": rows}, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, target)
        os.chmod(target, 0o600)
    except BaseException:
        Path(temporary_name).unlink(missing_ok=True)
        raise
    api.db.commit()
    return str(target)
