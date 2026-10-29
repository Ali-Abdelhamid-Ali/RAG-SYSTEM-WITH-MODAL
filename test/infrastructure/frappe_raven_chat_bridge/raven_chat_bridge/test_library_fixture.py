"""Unit coverage for the isolated Bench library catalog guard."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from infrastructure.frappe_raven_chat_bridge.raven_chat_bridge import library_fixture


class _Doc:
    def __init__(self, values):
        self.values = values
        self.custom = values.get("custom", 0)
        self.module = values.get("module")
        self.description = values.get("description")
        self.inserted = False

    def insert(self, *, ignore_permissions):
        assert ignore_permissions is True
        self.inserted = True
        return self


class _Database:
    def __init__(self, existing=None):
        self.existing = existing or {}
        self.commits = 0

    def exists(self, doctype, name):
        assert doctype == "DocType"
        return name in self.existing

    def commit(self):
        self.commits += 1


class _Frappe:
    def __init__(self, *, site, existing=None):
        self.local = SimpleNamespace(site=site)
        self.db = _Database(existing)
        self.inserted = []

    def get_doc(self, *args):
        if len(args) == 2:
            return self.db.existing[args[1]]
        document = _Doc(args[0])
        self.inserted.append(document)
        return document


def _enable(monkeypatch, fake):
    monkeypatch.setattr(library_fixture, "frappe", fake)
    monkeypatch.setenv(library_fixture.FIXTURE_OPT_IN, library_fixture.FIXTURE_OPT_IN_VALUE)


def test_catalog_fixture_requires_explicit_opt_in_and_exact_isolated_site(monkeypatch):
    monkeypatch.setattr(library_fixture, "frappe", _Frappe(site=library_fixture.FIXTURE_SITE))
    monkeypatch.delenv(library_fixture.FIXTURE_OPT_IN, raising=False)
    with pytest.raises(library_fixture.LibraryFixtureError, match="opt-in"):
        library_fixture.provision_catalog_doctypes()

    _enable(monkeypatch, _Frappe(site="not-raven.localhost"))
    with pytest.raises(library_fixture.LibraryFixtureError, match="isolated Raven site"):
        library_fixture.provision_catalog_doctypes()


def test_catalog_fixture_creates_only_minimal_owned_doctypes(monkeypatch):
    fake = _Frappe(site=library_fixture.FIXTURE_SITE)
    _enable(monkeypatch, fake)

    result = library_fixture.provision_catalog_doctypes()

    assert result.created_doctypes == ("Program Enrollment Course", "Student", "Program Enrollment")
    assert fake.db.commits == 1
    assert all(doc.values["custom"] == 1 for doc in fake.inserted)
    assert all(doc.values["description"] == library_fixture.FIXTURE_MARKER for doc in fake.inserted)
    enrollment = next(doc.values for doc in fake.inserted if doc.values["name"] == "Program Enrollment")
    assert enrollment["is_submittable"] == 1
    assert any(field["fieldname"] == "courses" and field["options"] == "Program Enrollment Course" for field in enrollment["fields"])


def test_catalog_fixture_refuses_existing_nonfixture_doctype(monkeypatch):
    existing = _Doc({"custom": 0, "module": "Education", "description": "real catalog"})
    fake = _Frappe(site=library_fixture.FIXTURE_SITE, existing={"Student": existing})
    _enable(monkeypatch, fake)

    with pytest.raises(library_fixture.LibraryFixtureError, match="Student"):
        library_fixture.provision_catalog_doctypes()

    assert fake.inserted == []
    assert fake.db.commits == 0


def test_catalog_fixture_reuses_only_its_own_existing_doctype(monkeypatch):
    owned = _Doc({"custom": 1, "module": library_fixture.FIXTURE_MODULE, "description": library_fixture.FIXTURE_MARKER})
    fake = _Frappe(site=library_fixture.FIXTURE_SITE, existing={"Student": owned})
    _enable(monkeypatch, fake)

    result = library_fixture.provision_catalog_doctypes()

    assert result.created_doctypes == ("Program Enrollment Course", "Program Enrollment")
    assert fake.db.commits == 1


def test_cohort_layout_encodes_target_course_isolation_without_namesake_collision():
    members = [library_fixture._cohort_member(number) for number in range(1, 7)]

    assert [member.course for member in members[:4]] == [library_fixture.COHORT_COURSE] * 4
    assert members[0].program == members[1].program == members[5].program
    assert len({members[0].program, members[2].program, members[3].program}) == 3
    assert members[4].course.endswith("-other")
    assert all(member.channel_id == "" for member in members)


def test_cohort_provision_uses_one_existing_bridge_bot_and_dm_per_student(monkeypatch):
    fake = _Frappe(site=library_fixture.FIXTURE_SITE)
    _enable(monkeypatch, fake)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(library_fixture, "provision_catalog_doctypes", lambda: library_fixture.CatalogProvisionResult(()))
    monkeypatch.setattr(library_fixture, "_ensure_role", lambda _api, role, _created: calls.append(("role", role)))
    monkeypatch.setattr(library_fixture, "_ensure_fixture_user", lambda _api, *, user_id, roles: calls.append(("user", user_id)))
    def enroll(_api, *, member):
        calls.append(("enrollment", member.user_id))
        return (f"actual-{member.student_id}", f"actual-{member.enrollment_id}")
    monkeypatch.setattr(library_fixture, "_ensure_student_enrollment", enroll)

    def provision(_api, *, member):
        calls.append(("assistant", member.user_id))
        return (f"{member.user_id} assistant", f"bot-raven-{member.student_id}", f"dm-{member.student_id}")

    monkeypatch.setattr(library_fixture, "_provision_student_assistant", provision)
    monkeypatch.setattr(library_fixture, "_assert_student_direct_message", lambda _api, *, member, bot_name, assistant_raven_user, channel_id: calls.append(("dm", f"{member.user_id}:{assistant_raven_user}:{channel_id}")))

    result = library_fixture.provision_six_student_cohort()

    assert len(result.members) == 6
    assert result.moderator_user_id == library_fixture.COHORT_MODERATOR
    assert [member.assistant_bot_name for member in result.members] == [f"{member.user_id} assistant" for member in result.members]
    assert len({member.assistant_raven_user for member in result.members}) == 6
    assert len({member.channel_id for member in result.members}) == 6
    assert [user for kind, user in calls if kind == "enrollment"] == [member.user_id for member in result.members]
    assert [user for kind, user in calls if kind == "assistant"] == [member.user_id for member in result.members]
    assert fake.db.commits == 1


def test_fixture_enrollment_uses_frappe_assigned_names_instead_of_assumed_document_names():
    member = library_fixture._cohort_member(1)

    class _Created:
        name = "Student-0007"

        def insert(self, *, ignore_permissions):
            assert ignore_permissions is True
            return self

    class _Enrollment:
        name = "Program Enrollment-0003"

        def insert(self, *, ignore_permissions):
            assert ignore_permissions is True
            return self

        def submit(self):
            return self

    class _Api:
        def get_all(self, doctype, *, filters, fields, limit_page_length):
            assert limit_page_length == 2
            assert fields
            return []

        def get_doc(self, values):
            return _Created() if values["doctype"] == "Student" else _Enrollment()

    assert library_fixture._ensure_student_enrollment(_Api(), member=member) == (
        "Student-0007", "Program Enrollment-0003"
    )


def test_direct_message_validation_rejects_another_students_bot_or_dm(monkeypatch):
    member = library_fixture._cohort_member(1)

    class Database:
        def exists(self, doctype, filters):
            assert doctype == "Raven Channel Member"
            return True

    wrong_bot = SimpleNamespace(student_user=library_fixture._cohort_member(2).user_id, raven_user="bot-raven-2")
    channel = SimpleNamespace(is_direct_message=True, dm_user_1=member.user_id, dm_user_2="bot-raven-2")
    api = SimpleNamespace(
        db=Database(),
        get_doc=lambda doctype, name: wrong_bot if doctype == "Raven Bot" else channel,
    )

    with pytest.raises(library_fixture.LibraryFixtureError, match="not owned"):
        library_fixture._assert_student_direct_message(
            api, member=member, bot_name="wrong-bot", assistant_raven_user="bot-raven-2", channel_id="dm-wrong",
        )


def test_direct_message_validation_rejects_cross_student_participants():
    member = library_fixture._cohort_member(1)
    bot = SimpleNamespace(student_user=member.user_id, raven_user="bot-raven-1")
    channel = SimpleNamespace(
        is_direct_message=True, dm_user_1=library_fixture._cohort_member(2).user_id, dm_user_2="bot-raven-1"
    )
    api = SimpleNamespace(
        db=SimpleNamespace(exists=lambda *_args: True),
        get_doc=lambda doctype, name: bot if doctype == "Raven Bot" else channel,
    )

    with pytest.raises(library_fixture.LibraryFixtureError, match="participants"):
        library_fixture._assert_student_direct_message(
            api, member=member, bot_name=f"{member.user_id} assistant", assistant_raven_user="bot-raven-1", channel_id="dm-cross",
        )


def test_student_assistant_provisioning_uses_existing_contract_and_restores_operator(monkeypatch):
    member = library_fixture._cohort_member(1)
    session = SimpleNamespace(user="operator@example.invalid", sid="operator-session", data={"keep": True})
    switched: list[str] = []

    def set_user(user):
        switched.append(user)
        session.user = user

    api = SimpleNamespace(session=session, set_user=set_user)
    observed: list[str] = []
    provisioning = SimpleNamespace(
        _student_bot_name=lambda user: f"{user} assistant",
        ensure_assistant=lambda: observed.append(session.user) or {
            "bot_name": f"{member.user_id} assistant",
            "raven_user": "bot-raven-one",
            "parent_channel_id": "dm-one",
        },
    )
    monkeypatch.setattr(library_fixture, "_bridge_provisioning", lambda: provisioning)

    assert library_fixture._provision_student_assistant(api, member=member) == (
        f"{member.user_id} assistant", "bot-raven-one", "dm-one"
    )
    assert observed == [member.user_id]
    assert switched == [member.user_id, "operator@example.invalid"]
    assert (session.user, session.sid, session.data) == ("operator@example.invalid", "operator-session", {"keep": True})


def test_student_assistant_provisioning_rejects_a_shared_or_foreign_bot(monkeypatch):
    member = library_fixture._cohort_member(1)
    session = SimpleNamespace(user="operator@example.invalid")
    api = SimpleNamespace(session=session, set_user=lambda user: setattr(session, "user", user))
    provisioning = SimpleNamespace(
        _student_bot_name=lambda user: f"{user} assistant",
        ensure_assistant=lambda: {
            "bot_name": "shared assistant", "raven_user": "shared-raven", "parent_channel_id": "dm-one"
        },
    )
    monkeypatch.setattr(library_fixture, "_bridge_provisioning", lambda: provisioning)

    with pytest.raises(library_fixture.LibraryFixtureError, match="non-owner bot"):
        library_fixture._provision_student_assistant(api, member=member)
    assert session.user == "operator@example.invalid"

def test_fixture_user_repairs_only_missing_required_roles(monkeypatch):
    class User:
        name = "user@example.invalid"
        email = "user@example.invalid"
        first_name = "RAG Library Fixture"
        roles = [SimpleNamespace(role="Student")]
        repaired = None

        def add_roles(self, *roles):
            self.repaired = roles

        def save(self, *, ignore_permissions):
            assert ignore_permissions is True

    user = User()

    class Database:
        def exists(self, doctype, name):
            return doctype == "User" and name == user.name

    fake = SimpleNamespace(db=Database(), get_doc=lambda *_: user)
    library_fixture._ensure_fixture_user(fake, user_id=user.name, roles=("Student", "Raven User"))

    assert user.repaired == ("Raven User",)


def test_browser_credentials_refuse_a_nonfixture_user(monkeypatch):
    member = library_fixture._cohort_member(1)
    result = library_fixture.CohortProvisionResult(
        members=(member,), moderator_user_id=library_fixture.COHORT_MODERATOR,
        created_roles=(), catalog=library_fixture.CatalogProvisionResult(())
    )
    fake = SimpleNamespace(
        get_doc=lambda *_: SimpleNamespace(name=member.user_id, email=member.user_id, first_name="not fixture"),
    )
    monkeypatch.setattr(library_fixture, "provision_six_student_cohort", lambda: result)
    monkeypatch.setattr(library_fixture, "_require_isolated_fixture", lambda: fake)
    with pytest.raises(library_fixture.LibraryFixtureError, match="non-fixture"):
        library_fixture.provision_cohort_browser_credentials()


def test_cohort_students_get_raven_access_only_through_ensure_assistant():
    """A ``Raven User`` role added by the fixture would let Frappe promote the
    student to a System User (Raven 3's role has desk_access), and
    ensure_assistant refuses a System User as staff."""

    import inspect

    source = inspect.getsource(library_fixture.provision_six_student_cohort)
    assert '_ensure_fixture_user(api, user_id=member.user_id, roles=("Student",))' in source
    assert '"Raven User"' not in source
