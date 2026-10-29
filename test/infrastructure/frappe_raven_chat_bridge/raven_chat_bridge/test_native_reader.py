"""Native-reader provenance payload coverage without a Frappe site."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import importlib
import json
import logging
import re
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
    frappe.conf = {}
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.get_installed_apps = lambda: []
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


def test_native_reader_image_evidence_binds_the_same_question_revision_and_private_file(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    reader = _reader(monkeypatch)
    content = b"\x89PNG\r\n\x1a\nimage"
    question = types.SimpleNamespace(name="question", channel_id="parent-dm", rag_chat_source_revision=4, message_batch_id="batch-a")
    channel = types.SimpleNamespace(name="thread")
    bot = types.SimpleNamespace(name="bot")
    image = types.SimpleNamespace(
        name="image", owner="student@example.invalid", channel_id="parent-dm", is_bot_message=False,
        bot=None, message_type="Image", message_batch_id="batch-a", file="/private/files/eye.png",
    )
    root = tmp_path / "private" / "files"
    root.mkdir(parents=True)
    (root / "eye.png").write_bytes(content)
    file_doc = types.SimpleNamespace(
        file_url=image.file, get_full_path=lambda: str(root / "eye.png"),
        name="FILE-1", owner="student@example.invalid", is_private=1,
        attached_to_doctype="Raven Message", attached_to_name="image", attached_to_field="file",
        get_content=lambda: content,
    )
    monkeypatch.setattr(reader, "_verified_source", lambda **_kwargs: (question, bot, channel))
    reader.frappe.get_all = lambda *a, **k: [{"name": "FILE-1"}]
    reader.frappe.get_site_path = lambda *parts: str(tmp_path.joinpath(*parts))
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

    reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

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

    payload = reader.library_identity(owner_user_id="علي@example.invalid", lms_access_contract="lms-access-v1")

    assert payload == {
        "lms_access_contract": "lms-access-v1",
        "owner_user_id": "علي@example.invalid",
        "enabled": True,
        "roles": ["LMS Student", "Student"],
        "has_student_record": True,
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
        reader.library_identity(owner_user_id="student@example.invalid ", lms_access_contract="lms-access-v1")
    with pytest.raises(ValueError, match="identity is invalid"):
        reader.library_identity(owner_user_id="a" * 141, lms_access_contract="lms-access-v1")


def test_library_identity_denies_an_unknown_or_disabled_user_with_no_partial_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both denials are the same answer, and neither returns a field."""

    reader = _reader(monkeypatch)

    for enabled in (None, 0, False, "", "0"):
        _identity_site(reader, enabled=enabled)
        with pytest.raises(PermissionError, match="not authorized"):
            reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


def test_library_identity_refuses_a_list_that_exceeds_the_bound_the_client_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusing beats truncating: a dropped role would deny with no signal."""

    reader = _reader(monkeypatch)
    _identity_site(reader, roles=tuple(f"Role-{index:03d}" for index in range(65)))
    with pytest.raises(ValueError, match="role count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

    _identity_site(reader, courses=tuple(f"C-{index:04d}" for index in range(513)))
    with pytest.raises(ValueError, match="course count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


def test_library_identity_returns_a_whole_body_when_the_bench_has_no_enrolment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enrolment *policy* is ours; the bridge reports, it does not deny."""

    reader = _reader(monkeypatch)
    _identity_site(reader, students=(), roles=("Moderator",))

    payload = reader.library_identity(owner_user_id="moderator@example.invalid", lms_access_contract="lms-access-v1")

    assert payload == {
        "lms_access_contract": "lms-access-v1",
        "owner_user_id": "moderator@example.invalid", "enabled": True,
        "has_student_record": False,
        "roles": ["Moderator"], "program": None, "course_source_ids": [], "lms_course_ids": [],
    }


def test_library_identity_refuses_an_ambiguous_student_record_rather_than_picking_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _reader(monkeypatch)
    _identity_site(reader, students=("STUD-1", "STUD-2"))

    with pytest.raises(ValueError, match="student record is ambiguous"):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


def _assert_the_only_log_call_is_the_dropped_count(source: str) -> None:
    import ast

    tree = ast.parse(source)
    log_methods = {"debug", "info", "warning", "error", "exception", "critical", "log"}
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in log_methods
    ]
    assert len(calls) == 1
    (call,) = calls
    assert isinstance(call.func.value, ast.Call) and getattr(call.func.value.func, "id", None) == "_logger"
    assert call.func.attr == "warning" and not call.keywords
    message, count = call.args
    assert isinstance(message, ast.Constant) and message.value.count("%") == 1 and message.value.endswith("=%d")
    assert isinstance(count, ast.Name) and count.id == "dropped_lms_courses"
    getters = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "getLogger"
    ]
    assert len(getters) == 1 and [arg.value for arg in getters[0].args] == ["raven_chat_bridge.native_reader"]
    # The count is the tuple's second element and nothing else.
    assignments = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Tuple) and any(getattr(e, "id", None) == "dropped_lms_courses" for e in target.elts)
            for target in node.targets
        )
    ]
    assert len(assignments) == 1
    assert getattr(assignments[0].value.func, "id", None) == "enrolled_live_lms_courses"


def test_library_identity_keeps_every_identity_out_of_logs_metrics_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hardest property in the system, on the method that handles the data.

    Nothing in this module emits a metric, and it logs exactly one line: the
    bare count of LMS enrolments dropped for a name outside the contract
    (B1b).  That is pinned structurally below -- one ``_logger().warning``
    call, a literal format whose only placeholder is ``%d`` and one argument
    that is the count -- rather than by a sanitizer, because a sanitizer that
    has to be remembered gets forgotten.  The error paths are checked
    individually because a validation error that echoed its input would echo
    a student identity.
    """

    import logging

    reader = _reader(monkeypatch)
    # Every fragment of this identity shares the marker ``qz7``, which appears
    # in no message this module can raise -- so one substring check proves no
    # part of the subject leaked, local part or domain.
    identity = "qz7subject@qz7host.test"
    source = Path(reader.__file__).read_text(encoding="utf-8")
    assert "frappe.log" not in source
    _assert_the_only_log_call_is_the_dropped_count(source)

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
            reader.library_identity(owner_user_id=owner, lms_access_contract="lms-access-v1")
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

    payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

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

    assert reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")["lms_course_ids"] == []
    assert "LMS Enrollment" not in {name for name, _ in seen["get_all"]}


def test_library_identity_refuses_more_lms_enrolments_than_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=tuple(f"course-{index:04d}" for index in range(513)))

    with pytest.raises(ValueError, match="lms course count exceeds its bound"):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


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
    payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

    # The Education sources stay; the absent key tells the API the LMS was
    # unreadable, and the API grants no LMS source without the list.
    assert payload == {
        "lms_access_contract": "lms-access-v1",
        "owner_user_id": "student@example.invalid", "enabled": True,
        "has_student_record": True,
        "roles": ["Student"], "program": "MBBS", "course_source_ids": ["ANAT-101", "PHYS-101"],
    }


def test_more_lms_enrolments_than_the_bound_is_still_a_refusal_not_an_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=tuple(f"course-{index:04d}" for index in range(513)))

    from raven_chat_bridge.lms_read import LmsEnrollmentBoundExceeded

    with pytest.raises(LmsEnrollmentBoundExceeded):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


# --- B1b: every lms_course_ids name is a contract LmsName -----------------

_IDENTITY_SCHEMA = (
    Path(__file__).resolve().parents[4] / "test/contracts/lms/LmsIdentityExtension.schema.json"
)

# Names on both sides of each LmsName rule: length, surrounding whitespace,
# control (C0, DEL, C1) and format characters, and non-strings.
_LMS_NAME_CANDIDATES = (
    "anatomy-1", "Anatomy 101", "تشريح ١", "a" * 140, "a" * 141, "", " lead", "trail ", "\tlead",
    "trail\n", "nbsp\u00a0", "mid\u00a0space", "x\x00y", "x\x7fy", "x\x85y", "x\u00ady", "x\u200by",
    "x\u200fy", "x\u202ey", "x\u2060y", "x\u2066y", "x\ufeffy", "\ufeffbom", "ok\u2028ok", None, 7,
)


def _schema_accepts(item_schema: dict, value: object) -> bool:
    return (
        isinstance(value, str)
        and item_schema["minLength"] <= len(value) <= item_schema["maxLength"]
        and re.fullmatch(item_schema["pattern"], value) is not None
    )


def _assert_conforms_to_identity_extension(lms_course_ids: list[str]) -> None:
    schema = json.loads(_IDENTITY_SCHEMA.read_text(encoding="utf-8"))
    field = schema["properties"]["lms_course_ids"]
    assert field["type"] == "array" and field["uniqueItems"] is True
    assert isinstance(lms_course_ids, list)
    assert len(lms_course_ids) <= field["maxItems"]
    assert len(set(lms_course_ids)) == len(lms_course_ids)
    assert all(_schema_accepts(field["items"], value) for value in lms_course_ids)

    from scr.integrations.lms_contract import LmsIdentityExtension

    LmsIdentityExtension.model_validate({"lms_course_ids": lms_course_ids})


@pytest.mark.parametrize("value", _LMS_NAME_CANDIDATES)
def test_the_bridge_keeps_exactly_the_names_the_identity_schema_and_model_accept(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    from pydantic import TypeAdapter, ValidationError

    from scr.integrations.lms_contract import LmsName

    reader = _identity_reader(monkeypatch)
    lms = sys.modules["raven_chat_bridge.lms_read"]
    item_schema = json.loads(_IDENTITY_SCHEMA.read_text(encoding="utf-8"))["properties"]["lms_course_ids"]["items"]
    try:
        TypeAdapter(LmsName).validate_python(value, strict=True)
        model_accepts = True
    except ValidationError:
        model_accepts = False

    assert lms._is_name(value) is _schema_accepts(item_schema, value) is model_accepts
    assert lms.MAX_LMS_NAME_LENGTH == item_schema["maxLength"]
    assert lms._TEXT_PATTERN == item_schema["pattern"]

    _identity_site(
        reader,
        lms_enrollments=(value,),
        lms_courses=({"name": value, "published": 1, "upcoming": 0},),
    )
    payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")
    assert payload["lms_course_ids"] == ([value] if model_accepts else [])
    _assert_conforms_to_identity_extension(payload["lms_course_ids"])


def test_a_name_outside_the_contract_is_dropped_and_counted_without_the_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reader = _identity_reader(monkeypatch)
    bad = ("bad\u200bname-qz7", " lead-qz7", "a" * 141, "ctl\x01-qz7")
    seen = _identity_site(
        reader,
        lms_enrollments=("surgery-1", *bad, "anatomy-1", None),
        lms_courses=(
            {"name": "anatomy-1", "published": 1, "upcoming": 0},
            {"name": "surgery-1", "published": 1, "upcoming": 0},
            *({"name": name, "published": 1, "upcoming": 0} for name in bad),
        ),
    )

    with caplog.at_level(logging.DEBUG):
        payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

    # The valid enrolments survive and the Education sources are untouched,
    # where one bad name used to omit the whole LMS list.
    assert payload == {
        "lms_access_contract": "lms-access-v1",
        "owner_user_id": "student@example.invalid", "enabled": True, "roles": ["Student"],
        "has_student_record": True,
        "program": "MBBS", "course_source_ids": ["ANAT-101", "PHYS-101"],
        "lms_course_ids": ["anatomy-1", "surgery-1"],
    }
    _assert_conforms_to_identity_extension(payload["lms_course_ids"])
    # A dropped name is never even asked about.
    course_query = next(kwargs for name, kwargs in seen["get_all"] if name == "LMS Course")
    assert set(course_query["filters"]["name"][1]) == {"anatomy-1", "surgery-1"}
    records = [record for record in caplog.records if record.name.startswith("raven_chat_bridge")]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].args == (5,)
    rendered = records[0].getMessage()
    assert rendered == "raven_library_identity_lms_course_ids_dropped count=5"
    assert "qz7" not in rendered and "student" not in rendered and "a" * 141 not in rendered


def test_the_dropped_count_warning_is_rate_limited_per_count_and_interval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B1b review: one bad ``LMS Enrollment`` row must not log on every question."""

    reader = _identity_reader(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(reader.time, "monotonic", lambda: clock[0])

    def ask(enrollments: tuple[str, ...]) -> list[tuple]:
        _identity_site(reader, lms_enrollments=enrollments, lms_courses=())
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")
        assert payload["lms_course_ids"] == []
        return [record.args for record in caplog.records if record.name.startswith("raven_chat_bridge")]

    assert ask(("x\u2066y",)) == [(1,)]
    # The same count again inside the interval: the answer is unchanged, the log is quiet.
    clock[0] += reader._DROPPED_WARNING_INTERVAL_SECONDS - 1
    assert ask(("x\u2066y",)) == []
    # A different count is new information and is reported at once.
    assert ask(("x\u2066y", " lead")) == [(2,)]
    # Once the interval has passed, the original count is reported again.
    clock[0] += 1
    assert ask(("x\u2066y",)) == [(1,)]


def test_the_dropped_warning_memory_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(monkeypatch)
    for count in range(1, reader._DROPPED_WARNING_MAX_TRACKED + 1):
        assert reader._dropped_warning_due(count, now=0.0)
    assert len(reader._dropped_warning_last) == reader._DROPPED_WARNING_MAX_TRACKED
    assert not reader._dropped_warning_due(1, now=1.0)
    assert reader._dropped_warning_due(reader._DROPPED_WARNING_MAX_TRACKED + 1, now=1.0)
    assert len(reader._dropped_warning_last) == 1


def test_only_names_outside_the_contract_leave_an_empty_list_not_an_omission(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(reader, lms_enrollments=("x\u2066y",), lms_courses=())

    with caplog.at_level(logging.DEBUG):
        payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

    assert payload["lms_course_ids"] == []
    assert [record.args for record in caplog.records if record.name.startswith("raven_chat_bridge")] == [(1,)]


def test_valid_names_log_nothing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(
        reader, lms_enrollments=("anatomy-1",), lms_courses=({"name": "anatomy-1", "published": 1, "upcoming": 0},)
    )

    with caplog.at_level(logging.DEBUG):
        assert reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")["lms_course_ids"] == ["anatomy-1"]

    assert not [record for record in caplog.records if record.name.startswith("raven_chat_bridge")]


def test_the_full_bound_of_live_names_conforms_to_the_identity_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _identity_reader(monkeypatch)
    names = tuple(f"course-{index:04d}" for index in range(512))
    _identity_site(
        reader,
        lms_enrollments=names,
        lms_courses=tuple({"name": name, "published": 1, "upcoming": 0} for name in names),
    )

    payload = reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")

    assert payload["lms_course_ids"] == list(names)
    _assert_conforms_to_identity_extension(payload["lms_course_ids"])


def test_the_bound_counts_rows_before_any_name_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _identity_reader(monkeypatch)
    _identity_site(
        reader,
        lms_enrollments=(*(f"course-{index:04d}" for index in range(500)), *(f" bad-{index}" for index in range(13))),
    )

    from raven_chat_bridge.lms_read import LmsEnrollmentBoundExceeded

    with pytest.raises(LmsEnrollmentBoundExceeded):
        reader.library_identity(owner_user_id="student@example.invalid", lms_access_contract="lms-access-v1")


def _identity_reader(monkeypatch: pytest.MonkeyPatch):
    reader = _reader(monkeypatch)
    reader.frappe.conf = {}
    return reader


@pytest.mark.parametrize("has_student, role", [(True, "Student"), (False, "Student"), (True, "LMS Student"), (False, "LMS Student"), (False, "Moderator")])
def test_signed_identity_from_bridge_to_resolver_requires_student_without_programme(monkeypatch, has_student, role) -> None:
    """Real bridge output and signed HTTP client; only ORM/catalogue I/O is fake."""
    from contextlib import nullcontext
    import httpx
    from scr.integrations.library_access import (
        LIBRARY_IDENTITY_METHOD_PATH, LibraryIdentityDenied,
        RavenLibraryIdentityClient, RavenLibraryIdentityResolver, RavenLibraryIdentitySettings,
    )
    from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
    from scr.stores.library.contracts import canonical_lms_course_ref

    owner, course = "student@example.invalid", "anatomy-101"
    course_ref = canonical_lms_course_ref(course)
    reader = _reader(monkeypatch)
    _identity_site(reader, roles=(role,), students=("STUD-1",) if has_student else (),
                   enrollments=(), courses=(), lms_enrollments=(course,),
                   lms_courses=({"name": course, "published": 1, "upcoming": 0},))
    signed_requests = []

    def transport(request):
        assert request.method == "POST"
        assert "signature" in request.headers and "signature-input" in request.headers
        assert "content-digest" in request.headers
        body = json.loads(request.content)
        assert body == {"owner_user_id": owner, "lms_access_contract": "lms-access-v1"}
        signed_requests.append(request)
        payload = reader.library_identity(**body)
        assert payload["has_student_record"] is has_student
        assert payload["program"] is None and payload["course_source_ids"] == []
        assert payload["lms_course_ids"] == [course]
        assert "require_student_record" not in payload
        return httpx.Response(200, json={"message": payload})

    auth = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-api.localhost",
        keys=(ServiceKey(key_id="native-read-a", purpose=ServicePurpose.NATIVE_READ, site="raven.localhost", secret=b"n" * 32),),
        replay_redis_url="redis://localhost:6379/9", allow_insecure_same_host_http=True,
    )
    settings = RavenLibraryIdentitySettings(
        identity_url="https://raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH,
        site="raven.localhost", service_auth_settings=auth, cache_seconds=0,
    )

    class Result:
        def __init__(self, rows):
            self.rows = rows
        def mappings(self):
            return self
        def all(self):
            return self.rows

    queries = []
    class Catalogue:
        def execute(self, statement, values):
            query = str(statement)
            queries.append(query)
            if "information_schema.COLUMNS" in query:
                return Result([{"table_name": "rag_library_nodes", "column_name": key} for key in (
                    "kind", "course_ref", "source_context", "course_source_id", "study_level", "semester_ref", "source_system", "source_id", "lms_course_ref",
                )])
            assert "FROM rag_library_nodes" in query
            if "SELECT DISTINCT" in query:
                return Result([{"course_ref": course_ref}])
            assert "source_system = :source_system" in query
            return Result([{"course_ref": course_ref, "lms_course_ref": course_ref, "source_id": course, "source_system": "lms", "kind": "course"}])

    with httpx.Client(transport=httpx.MockTransport(transport)) as http:
        client = RavenLibraryIdentityClient(settings, client=http)
        resolver = RavenLibraryIdentityResolver(lambda: nullcontext(Catalogue()), identity_client=client)
        if not has_student and role != "Moderator":
            with pytest.raises(LibraryIdentityDenied, match="student record"):
                resolver.resolve(owner_user_id=owner)
            assert queries == []
        else:
            actor = resolver.resolve(owner_user_id=owner)
            assert actor.allowed_course_refs == frozenset({course_ref})
            assert actor.is_moderator() is (role == "Moderator")
    assert len(signed_requests) == 1


def _native_image_site(reader, monkeypatch, tmp_path):
    root = tmp_path / "private/files"
    root.mkdir(parents=True)
    path = root / "eye.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\nimage")
    question = types.SimpleNamespace(name="question", channel_id="thread", rag_chat_source_revision=4, message_batch_id="batch")
    image = types.SimpleNamespace(name="image", owner="student", channel_id="thread", is_bot_message=False,
        bot=None, message_type="Image", message_batch_id="batch", file="/private/files/eye.png")
    doc = types.SimpleNamespace(name="valid", owner="student", is_private=1, file_url=image.file, is_folder=0,
        attached_to_doctype="Raven Message", attached_to_name="image", attached_to_field="file",
        get_content=lambda: pytest.fail("unbounded File.get_content must never run"), get_full_path=lambda: str(path))
    wrong = types.SimpleNamespace(**{**vars(doc), "name": "unrelated-first", "owner": "another-student", "attached_to_name": "another-image"})
    docs = {"unrelated-first": wrong, "valid": doc}
    def get_all(doctype, **kwargs):
        assert doctype == "File" and kwargs["limit"] <= 3
        return [{"name": name} for name, row in docs.items() if all(getattr(row, key) == value for key, value in kwargs["filters"].items())]
    reader.frappe.get_all = get_all
    reader.frappe.get_doc = lambda doctype, key: image if doctype == "Raven Message" else docs[key]
    reader.frappe.get_site_path = lambda *parts: str(tmp_path.joinpath(*parts))
    monkeypatch.setattr(reader, "_verified_source", lambda **kwargs: (question, types.SimpleNamespace(name="bot"), types.SimpleNamespace(name="thread")))
    def verify():
        return reader._verified_native_image(owner_user_id="student", channel_id="thread", question_message_id="question", question_source_revision=4, attachment_id="image")
    return doc, image, path, verify


def test_native_image_deduplicated_url_uses_exact_private_owner_message_link(monkeypatch, tmp_path):
    reader = _reader(monkeypatch)
    doc, image, path, verify = _native_image_site(reader, monkeypatch, tmp_path)
    reference, content = verify()
    assert reference["server_handle"] == "valid" and content == path.read_bytes()


def test_native_image_checks_actual_size_before_any_read(monkeypatch, tmp_path):
    reader = _reader(monkeypatch)
    doc, image, path, verify = _native_image_site(reader, monkeypatch, tmp_path)
    with path.open("wb") as handle:
        handle.truncate(reader._MAX_NATIVE_IMAGE_BYTES + 1)
    from unittest.mock import patch
    import builtins
    original_open = builtins.open
    class Handle:
        def __enter__(self): self.real = original_open(path, "rb"); return self
        def __exit__(self, *args): self.real.close()
        def fileno(self): return self.real.fileno()
        def read(self, *args): pytest.fail("oversize image must be rejected before read")
    with patch.object(builtins, "open", lambda *args, **kwargs: Handle()):
        with pytest.raises(ValueError, match="content is invalid"):
            verify()


@pytest.mark.parametrize("invalid", ["outside", "remote", "public", "wrong_owner", "wrong_link", "wrong_field"])
def test_native_image_rejects_unsafe_paths_and_nonexact_file_binding(monkeypatch, tmp_path, invalid):
    reader = _reader(monkeypatch)
    doc, image, path, verify = _native_image_site(reader, monkeypatch, tmp_path)
    if invalid == "outside":
        outside = tmp_path / "outside.png"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
    elif invalid == "remote":
        image.file = "https://external.invalid/image.png"
    elif invalid == "public":
        image.file = "/files/eye.png"
    elif invalid == "wrong_owner":
        doc.owner = "another"
    elif invalid == "wrong_link":
        doc.attached_to_name = "another-image"
    else:
        doc.attached_to_field = "secret"
    with pytest.raises(PermissionError):
        verify()
