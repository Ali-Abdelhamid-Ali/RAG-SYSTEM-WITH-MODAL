"""The dev_static identity source answers like Frappe, and only in development."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scr.integrations.dev_identity import (
    DevIdentitySettingsError,
    LibraryIdentitySourceSettings,
    StaticStudentIdentity,
    load_dev_identity_file,
)
from scr.integrations.library_access import (
    LibraryIdentityDenied,
    LibraryIdentityUnavailable,
    StudentIdentityPort,
)

STUDENT = "student01@example.com"
ADMIN = "admin@example.com"


def _file(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "identities.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _identity(tmp_path: Path) -> StaticStudentIdentity:
    path = _file(tmp_path, {"users": {
        STUDENT: {"roles": ["Student", "LMS Student"], "has_student_record": True, "lms_courses": ["ANATOMY"]},
        ADMIN: {"roles": ["System Manager"]},
    }})
    return StaticStudentIdentity.from_settings(LibraryIdentitySourceSettings(source="dev_static", file=path))


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {"LIBRARY_IDENTITY_SOURCE": "dev_static", "LIBRARY_DEV_IDENTITY_FILE": str(tmp_path / "x.json"), **extra}


def test_the_default_source_is_frappe_rest() -> None:
    assert LibraryIdentitySourceSettings.from_environment({}).source == "frappe_rest"
    assert LibraryIdentitySourceSettings.from_environment({"LIBRARY_IDENTITY_SOURCE": "frappe_rest"}).file is None


@pytest.mark.parametrize("environment", [None, "production", "staging", ""])
def test_dev_static_is_refused_outside_development(tmp_path: Path, environment: str | None) -> None:
    env = _env(tmp_path)
    if environment is not None:
        env["RAVEN_SERVICE_AUTH_ENVIRONMENT"] = environment
    with pytest.raises(DevIdentitySettingsError, match="refused"):
        LibraryIdentitySourceSettings.from_environment(env)


@pytest.mark.parametrize("environment", ["isolated", "development", "Development"])
def test_dev_static_is_accepted_in_development(tmp_path: Path, environment: str) -> None:
    settings = LibraryIdentitySourceSettings.from_environment(
        _env(tmp_path, RAVEN_SERVICE_AUTH_ENVIRONMENT=environment)
    )
    assert settings.source == "dev_static" and settings.file == tmp_path / "x.json"


@pytest.mark.parametrize(
    "env",
    [
        {"LIBRARY_IDENTITY_SOURCE": "static"},
        {"LIBRARY_IDENTITY_SOURCE": "dev_static", "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated"},
        {"LIBRARY_IDENTITY_SOURCE": "dev_static", "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated",
         "LIBRARY_DEV_IDENTITY_FILE": "relative.json"},
    ],
)
def test_bad_settings_are_refused(env: dict[str, str]) -> None:
    with pytest.raises(DevIdentitySettingsError):
        LibraryIdentitySourceSettings.from_environment(env)


def test_it_implements_the_port_and_answers_with_frappe_shaped_evidence(tmp_path: Path) -> None:
    identity = _identity(tmp_path)
    assert isinstance(identity, StudentIdentityPort)
    evidence = identity.fetch(STUDENT)
    assert evidence.owner_user_id == STUDENT and evidence.enabled
    assert evidence.roles == frozenset({"Student", "LMS Student"})
    assert evidence.lms_course_ids == frozenset({"ANATOMY"})
    assert evidence.has_student_record is True and evidence.program is None
    assert identity.fetch_fresh(ADMIN).roles == frozenset({"System Manager"})


def test_an_unknown_user_is_denied(tmp_path: Path) -> None:
    with pytest.raises(LibraryIdentityDenied):
        _identity(tmp_path).fetch("nobody@example.com")


def test_lessons_are_readable_only_in_enrolled_courses(tmp_path: Path) -> None:
    identity = _identity(tmp_path)
    assert identity.authorize_lms_lessons(owner_user_id=STUDENT, course="ANATOMY", lessons=("a", "b")) == {"a", "b"}
    assert identity.authorize_lms_lessons(owner_user_id=STUDENT, course="PHYSIO", lessons=("a",)) == frozenset()
    with pytest.raises(LibraryIdentityUnavailable):
        identity.authorize_lms_lessons(owner_user_id=STUDENT, course="ANATOMY", lessons=())


@pytest.mark.parametrize(
    "payload",
    [{}, {"users": {}}, {"users": {STUDENT: {"roles": "Student"}}}, {"users": {STUDENT: {"unknown": 1}}}],
)
def test_a_malformed_file_is_refused(tmp_path: Path, payload: object) -> None:
    with pytest.raises(DevIdentitySettingsError, match="expected shape"):
        load_dev_identity_file(_file(tmp_path, payload))


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(DevIdentitySettingsError, match="not readable"):
        load_dev_identity_file(tmp_path / "missing.json")


def test_the_rest_composition_picks_dev_static(tmp_path: Path) -> None:
    from scr.integrations.frappe_rest.composition import RavenIntegration

    path = _file(tmp_path, {"users": {STUDENT: {"lms_courses": ["ANATOMY"]}}})
    integration = RavenIntegration(
        mode="rest", rest_client=object(),  # never touched by the dev source
        identity_source=LibraryIdentitySourceSettings(source="dev_static", file=path),
    )
    client = integration.library_identity_client()
    assert isinstance(client, StaticStudentIdentity)
    assert client.fetch(STUDENT).lms_course_ids == frozenset({"ANATOMY"})
