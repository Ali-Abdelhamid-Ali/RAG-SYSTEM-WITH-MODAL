"""Native-reader provenance payload coverage without a Frappe site."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _reader(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    events = types.ModuleType("raven_chat_bridge.events")
    events._authorized_thread_bot = lambda *_args: None
    events._require_callback_request = lambda **_kwargs: None
    events._text = lambda value: getattr(value, "text", "")
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    auth = types.ModuleType("raven_chat_bridge.service_auth")
    auth.service_purpose = lambda value: value
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.service_auth", auth)
    return importlib.import_module("raven_chat_bridge.native_reader")


def test_native_reader_payload_preserves_verified_source_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(monkeypatch)
    now = datetime(2026, 9, 30, tzinfo=UTC)
    source = types.SimpleNamespace(channel_id="thread", rag_chat_source_revision=3, name="source", creation=now, text="سؤال")
    channel = types.SimpleNamespace(name="thread", creation=now, last_message_timestamp=now)
    bot = types.SimpleNamespace(name="student-bot")

    payload = reader._payload(source=source, owner_user_id="student@example.invalid", bot=bot, channel=channel)

    assert payload["source_revision"] == 3
    assert payload["conversation_channel_id"] == "thread"


def test_native_reader_image_evidence_binds_the_same_question_revision_and_private_file(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(monkeypatch)
    content = b"\x89PNG\r\n\x1a\nimage"
    question = types.SimpleNamespace(name="question", channel_id="parent-dm", rag_chat_source_revision=4, message_batch_id="batch-a")
    channel = types.SimpleNamespace(name="thread")
    bot = types.SimpleNamespace(name="bot")
    image = types.SimpleNamespace(
        name="image", owner="student@example.invalid", channel_id="parent-dm", is_bot_message=False,
        bot=None, message_type="Image", message_batch_id="batch-a", file="/private/files/eye.png",
    )
    file_doc = types.SimpleNamespace(
        name="FILE-1", owner="student@example.invalid", is_private=1,
        attached_to_doctype="Raven Message", attached_to_name="image", attached_to_field="file",
        get_content=lambda: content,
    )
    monkeypatch.setattr(reader, "_verified_source", lambda **_kwargs: (question, bot, channel))
    reader.frappe.get_doc = lambda doctype, _key: image if doctype == "Raven Message" else file_doc

    reference, returned = reader._verified_native_image(
        owner_user_id="student@example.invalid", channel_id="thread", question_message_id="question",
        question_source_revision=4, attachment_id="image",
    )

    assert returned == content
    assert reference == {
        "attachment_id": "image", "source_message_id": "question", "source_revision": 4,
        "server_handle": "FILE-1", "media_type": "image/png", "byte_size": len(content),
        "sha256": sha256(content).hexdigest(),
    }


def test_native_reader_rejects_image_from_a_different_batch_before_content_read(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(monkeypatch)
    question = types.SimpleNamespace(name="question", channel_id="thread", rag_chat_source_revision=1, message_batch_id="batch-a")
    image = types.SimpleNamespace(
        name="image", owner="student@example.invalid", channel_id="thread", is_bot_message=False,
        bot=None, message_type="Image", message_batch_id="batch-b", file="/private/files/eye.png",
    )
    monkeypatch.setattr(reader, "_verified_source", lambda **_kwargs: (question, types.SimpleNamespace(name="bot"), types.SimpleNamespace(name="thread")))
    reader.frappe.get_doc = lambda _doctype, _key: image

    with pytest.raises(PermissionError, match="not authorized"):
        reader._verified_native_image(
            owner_user_id="student@example.invalid", channel_id="thread", question_message_id="question",
            question_source_revision=1, attachment_id="image",
        )


# --- the identity boundary: one whitelisted method, no channel -------------
#
# These exercise the only bridge method the isolated library's identity
# resolver calls.  Its expectations are a contract: the client is already
# written, pins the dotted path at startup, and denies on any shape it does
# not recognise.


def _identity_site(
    reader,
    *,
    enabled: object = 1,
    roles: tuple[str, ...] = ("Student",),
    students: tuple[str, ...] = ("STUD-1",),
    enrollments: tuple[dict, ...] = ({"name": "ENR-1", "program": "MBBS"},),
    courses: tuple[str, ...] = ("ANAT-101", "PHYS-101"),
    lms_enrollments: tuple[str, ...] = (),
    lms_courses: tuple[dict, ...] = (),
    lms_installed: bool = True,
) -> dict:
    """Install a Frappe ORM stub; no bench, no database, no network."""

    seen: dict[str, list] = {"get_value": [], "get_all": []}

    def exists(doctype: str, name: object) -> object:
        if doctype == "DocType" and name == "LMS Enrollment":
            return name if lms_installed else None
        raise AssertionError(f"unexpected exists for {doctype}")

    def lms_course_rows(kwargs: dict) -> list:
        wanted = set(kwargs["filters"]["name"][1])
        return [dict(row) for row in lms_courses if row["name"] in wanted]

    def get_value(doctype: str, name: object, field: str) -> object:
        seen["get_value"].append((doctype, name, field))
        if doctype == "User" and field == "enabled":
            return enabled
        raise AssertionError(f"unexpected get_value for {doctype}")

    def get_all(doctype: str, **kwargs: object) -> list:
        seen["get_all"].append((doctype, kwargs))
        if doctype == "LMS Course":
            return lms_course_rows(kwargs)
        return {
            "Has Role": list(roles),
            "Student": list(students),
            "Program Enrollment": [dict(row) for row in enrollments],
            "Program Enrollment Course": list(courses),
            "LMS Enrollment": list(lms_enrollments),
        }[doctype]

    reader.frappe.db = types.SimpleNamespace(get_value=get_value, exists=exists)
    reader.frappe.get_all = get_all
    return seen


def test_library_identity_dotted_path_is_exactly_what_the_client_pins_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename fails the build here rather than a student's request there.

    An RFC 9421 signature covers the request target, so the client validates
    this path at startup and a near-miss would otherwise surface as a
    signature failure at request time.  The path is built from the real module
    and function names, so renaming either one fails this test.
    """

    from scr.integrations.library_access import LIBRARY_IDENTITY_METHOD_PATH

    reader = _reader(monkeypatch)

    dotted = f"{reader.__name__}.{reader.library_identity.__name__}"

    assert dotted == "raven_chat_bridge.native_reader.library_identity"
    assert LIBRARY_IDENTITY_METHOD_PATH == f"/api/method/{dotted}"


def test_library_identity_authenticates_owner_only_and_never_claims_a_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _reader(monkeypatch)
    _identity_site(reader)
    captured: dict = {}
    monkeypatch.setattr(reader, "_require_callback_request", lambda **kwargs: captured.update(kwargs))

    reader.library_identity(owner_user_id="student@example.invalid")

    assert captured["owner_user_id"] == "student@example.invalid"
    assert captured["channel_id"] is None
    # The opt-out is explicit, so the six channel-bound methods cannot reach
    # the owner-only path by accident.
    assert captured["require_channel_claim"] is False
    assert captured["purpose"] == "native-read"


def test_library_identity_response_matches_the_client_contract_and_echoes_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _reader(monkeypatch)
    seen = _identity_site(
        reader,
        roles=("LMS Student", "Student", "Student"),
        courses=("PHYS-101", "ANAT-101", "ANAT-101"),
    )

    payload = reader.library_identity(owner_user_id="علي@example.invalid")

    assert payload == {
        "owner_user_id": "علي@example.invalid",
        "enabled": True,
        "roles": ["LMS Student", "Student"],
        "program": "MBBS",
        "course_source_ids": ["ANAT-101", "PHYS-101"],
        "lms_course_ids": [],
    }
    # Our canonical reference format and `rag_library_nodes` stay on our side.
    assert "course_ref" not in payload
    assert not any(
        isinstance(value, str) and "course_ref" in value
        for value in reader._bounded_values.__code__.co_consts
    )
    # Only the submitted enrolment counts, newest first, and the doctypes read
    # are the five declared ones -- nothing else in their schema is touched.
    enrollment = next(kwargs for name, kwargs in seen["get_all"] if name == "Program Enrollment")
    assert enrollment["filters"]["docstatus"] == 1
    assert enrollment["order_by"] == "enrollment_date desc, creation desc"
    assert enrollment["limit_page_length"] == 1
    assert {name for name, _ in seen["get_all"]} == {
        "Has Role", "Student", "Program Enrollment", "Program Enrollment Course", "LMS Enrollment",
    }
    assert seen["get_value"] == [("User", "علي@example.invalid", "enabled")]


def test_library_identity_echo_rejects_a_whitespace_variant_instead_of_normalizing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``utf8mb4_unicode_ci`` ignores trailing spaces; Python does not."""

    reader = _reader(monkeypatch)
    _identity_site(reader)

    with pytest.raises(ValueError, match="identity is invalid"):
        reader.library_identity(owner_user_id="student@example.invalid ")
    with pytest.raises(ValueError, match="identity is invalid"):
        reader.library_identity(owner_user_id="a" * 141)


def test_library_identity_denies_an_unknown_or_disabled_user_with_no_partial_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both denials are the same answer, and neither returns a field."""

    reader = _reader(monkeypatch)

    for enabled in (None, 0, False, "", "0"):
        _identity_site(reader, enabled=enabled)
        with pytest.raises(PermissionError, match="not authorized"):
            reader.library_identity(owner_user_id="student@example.invalid")


def test_library_identity_refuses_a_list_that_exceeds_the_bound_the_client_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing beats truncating: a dropped role would deny with no signal."""

    reader = _reader(monkeypatch)
    _identity_site(reader, roles=tuple(f"Role-{index:03d}" for index in range(65)))
    with pytest.raises(ValueError, match="role count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid")

    _identity_site(reader, courses=tuple(f"C-{index:04d}" for index in range(513)))
    with pytest.raises(ValueError, match="course count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid")


def test_library_identity_returns_a_whole_body_when_the_bench_has_no_enrolment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enrolment *policy* is ours; the bridge reports, it does not deny."""

    reader = _reader(monkeypatch)
    _identity_site(reader, students=(), roles=("Moderator",))

    payload = reader.library_identity(owner_user_id="moderator@example.invalid")

    assert payload == {
        "owner_user_id": "moderator@example.invalid", "enabled": True,
        "roles": ["Moderator"], "program": None, "course_source_ids": [], "lms_course_ids": [],
    }


def test_library_identity_refuses_an_ambiguous_student_record_rather_than_picking_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _reader(monkeypatch)
    _identity_site(reader, students=("STUD-1", "STUD-2"))

    with pytest.raises(ValueError, match="student record is ambiguous"):
        reader.library_identity(owner_user_id="student@example.invalid")


def test_library_identity_keeps_every_identity_out_of_logs_metrics_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hardest property in the system, on the method that handles the data.

    Nothing in this module logs or emits a metric at all, which is the only
    way to guarantee it: a sanitizer that has to be remembered gets forgotten.
    The error paths are checked individually because a validation error that
    echoed its input would echo a student identity.
    """

    import logging

    reader = _reader(monkeypatch)
    # Every fragment of this identity shares the marker ``qz7``, which appears
    # in no message this module can raise -- so one substring check proves no
    # part of the subject leaked, local part or domain.
    identity = "qz7subject@qz7host.test"
    source = Path(reader.__file__).read_text(encoding="utf-8")
    assert "logging" not in source and "logger" not in source and "frappe.log" not in source

    caplog.set_level(logging.DEBUG)
    _identity_site(reader, enabled=None)
    raised: list[str] = []
    for owner, site in (
        (identity, {"enabled": None}),
        (identity, {"enabled": 0}),
        (identity + " ", {}),
        (identity, {"roles": tuple(f"R{index}" for index in range(65))}),
        (identity, {"students": ("A", "B")}),
        (identity, {"roles": ("\x00bad",)}),
        (identity, {"enrollments": ({"name": "ENR-1", "program": "x" * 300},)}),
    ):
        _identity_site(reader, **site)
        try:
            reader.library_identity(owner_user_id=owner)
        except (ValueError, PermissionError) as error:
            raised.append(str(error))
    assert len(raised) == 7
    assert all("qz7" not in message for message in raised)
    assert all(identity.strip() not in record.getMessage() for record in caplog.records)
    assert not [record for record in caplog.records if record.name.startswith("raven_chat_bridge")]


# --- M13 T5: LMS Enrollment courses, live ones only -----------------------


def test_library_identity_adds_the_live_lms_courses_the_user_is_enrolled_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    seen = _identity_site(
        reader,
        lms_enrollments=("surgery-1", "anatomy-1", "draft-1", "soon-1", "anatomy-1", "gone-1"),
        lms_courses=(
            {"name": "anatomy-1", "published": 1, "upcoming": 0},
            {"name": "surgery-1", "published": 1, "upcoming": None},
            {"name": "draft-1", "published": 0, "upcoming": 0},
            # Listed in the LMS catalogue as "coming soon"; no student can open it.
            {"name": "soon-1", "published": 1, "upcoming": 1},
        ),
    )

    payload = reader.library_identity(owner_user_id="student@example.invalid")

    assert payload["lms_course_ids"] == ["anatomy-1", "surgery-1"]
    enrollment = next(kwargs for name, kwargs in seen["get_all"] if name == "LMS Enrollment")
    assert enrollment["filters"] == {"member": "student@example.invalid"}
    assert enrollment["limit"] == 513

    from scr.integrations.lms_contract import LmsIdentityExtension

    LmsIdentityExtension.model_validate({"lms_course_ids": payload["lms_course_ids"]})


def test_library_identity_reports_no_lms_courses_on_a_site_without_the_lms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    seen = _identity_site(reader, lms_installed=False, lms_enrollments=("anatomy-1",))

    assert reader.library_identity(owner_user_id="student@example.invalid")["lms_course_ids"] == []
    assert "LMS Enrollment" not in {name for name, _ in seen["get_all"]}


def test_library_identity_refuses_more_lms_enrolments_than_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=tuple(f"course-{index:04d}" for index in range(513)))

    with pytest.raises(ValueError, match="lms course count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid")


@pytest.mark.parametrize(
    "failure",
    [
        # An LMS without the ``upcoming`` column, or a database error.
        RuntimeError("Unknown column 'upcoming' in 'field list'"),
        # ``frappe.ValidationError`` from a course name outside the contract.
        ValueError("Raven LMS name is invalid"),
    ],
)
def test_an_lms_read_failure_omits_the_lms_courses_and_keeps_the_identity(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=("anatomy-1",))
    get_all = reader.frappe.get_all

    def failing(doctype: str, **kwargs: object) -> list:
        if doctype == "LMS Course":
            raise failure
        return get_all(doctype, **kwargs)

    reader.frappe.get_all = failing
    payload = reader.library_identity(owner_user_id="student@example.invalid")

    # The Education sources stay; the absent key tells the API the LMS was
    # unreadable, and the API grants no LMS source without the list.
    assert payload == {
        "owner_user_id": "student@example.invalid", "enabled": True,
        "roles": ["Student"], "program": "MBBS", "course_source_ids": ["ANAT-101", "PHYS-101"],
    }


def test_more_lms_enrolments_than_the_bound_is_still_a_refusal_not_an_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=tuple(f"course-{index:04d}" for index in range(513)))

    from raven_chat_bridge.lms_read import LmsEnrollmentBoundExceeded

    with pytest.raises(LmsEnrollmentBoundExceeded):
        reader.library_identity(owner_user_id="student@example.invalid")


def _identity_reader(monkeypatch: pytest.MonkeyPatch):
    reader = _reader(monkeypatch)
    reader.frappe.conf = {}
    return reader
