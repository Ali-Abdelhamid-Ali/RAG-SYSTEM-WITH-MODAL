"""Offline pilot negative checks: no network, native body reads, or mutations."""
import importlib
import sys
import types
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1]
USER = "pilot@example.invalid"
COURSE = "pilot-course"


@pytest.fixture
def pilot(monkeypatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(SOURCE))
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_pilot_" + key: value for key, value in {
        "enabled": True, "site": "pilot.invalid", "user": USER, "course": COURSE,
        "phase": "bound", "parent_channel": "parent", "thread_channels": ["thread"],
    }.items()}
    frappe.conf["raven_chat_bridge_student_roles"] = ["Student"]
    frappe.session = types.SimpleNamespace(user=USER)
    frappe.local = types.SimpleNamespace(site="pilot.invalid")
    frappe.PermissionError = PermissionError
    frappe.get_installed_apps = lambda: []
    frappe.ValidationError = ValueError
    frappe.whitelist = lambda **kwargs: lambda fn: fn
    reads = []
    enrolled = [True]
    def get_all(doctype, **kwargs):
        reads.append((doctype, kwargs))
        if doctype == "User": return [{"name": USER, "enabled": 1}]
        if doctype == "Has Role": return [{"parent": USER, "role": "Student"}]
        if doctype == "LMS Enrollment": return [{"member": USER, "course": COURSE}] if enrolled[0] else []
        if doctype == "LMS Course": return [{"name": COURSE, "published": 1, "upcoming": 0}]
        raise AssertionError(f"Forbidden business read: {doctype}")
    frappe.get_all = get_all
    frappe.db = types.SimpleNamespace(exists=lambda *args: True, get_value=lambda *args: "parent")
    frappe.get_doc = lambda *args: types.SimpleNamespace(is_thread=True, channel_name="root")
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    return importlib.import_module("raven_chat_bridge.pilot_scope"), frappe, reads, enrolled


@pytest.mark.parametrize("key,value", [("enabled", "true"), ("phase", "other"), ("site", "elsewhere"), ("thread_channels", "thread")])
def test_malformed_config_denies(pilot, key, value):
    scope, frappe, _, _ = pilot
    frappe.conf["raven_chat_bridge_pilot_" + key] = value
    with pytest.raises(PermissionError): scope.require_channel(USER, "thread")


def test_missing_enable_with_pilot_fields_denies(pilot):
    scope, frappe, _, _ = pilot
    del frappe.conf["raven_chat_bridge_pilot_enabled"]
    with pytest.raises(PermissionError): scope.require_identity(USER)


def test_other_student_denied_before_any_lookup_or_bot_creation(pilot):
    scope, frappe, reads, _ = pilot
    module = importlib.import_module("raven_chat_bridge.provisioning")
    frappe.session.user = "other@example.invalid"
    with pytest.raises(PermissionError): module.ensure_assistant()
    assert reads == []


@pytest.mark.parametrize("channel", ["other", "THREAD", "thread "])
def test_other_channel_never_egresses(pilot, channel, monkeypatch):
    _, _, _, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    outbound = []
    monkeypatch.setattr(events.requests, "post", lambda *a, **k: outbound.append(1))
    events.call_chat_service(channel_id=channel, user=USER, question_id="old-job", question="text")
    assert outbound == []


def test_queued_job_revoked_enrollment_has_zero_reads_of_message_and_zero_egress(pilot, monkeypatch):
    _, frappe, reads, enrolled = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    enrolled[0] = False
    outbound = []
    monkeypatch.setattr(events.requests, "post", lambda *a, **k: outbound.append(1))
    events.call_chat_service(channel_id="thread", user=USER, question_id="old-job", question="text")
    assert outbound == []
    assert all(doctype != "Raven Message" for doctype, _ in reads)


def test_bootstrap_allows_identity_only_and_no_worker_egress(pilot):
    scope, frappe, _, _ = pilot
    frappe.conf["raven_chat_bridge_pilot_phase"] = "bootstrap"
    scope.require_identity(USER, bootstrap=True)
    with pytest.raises(PermissionError): scope.require_channel(USER, "thread")
    with pytest.raises(PermissionError): scope.require_lms()


def test_bound_thread_native_parent_must_match(pilot):
    scope, frappe, _, _ = pilot
    scope.require_channel(USER, "thread")
    frappe.db.get_value = lambda *args: "another-parent"
    with pytest.raises(PermissionError): scope.require_channel(USER, "thread")


def test_other_lesson_denied_before_body_read(pilot):
    _, frappe, reads, _ = pilot
    module = importlib.import_module("raven_chat_bridge.lms_read")
    original = frappe.get_all
    def get_all(doctype, **kwargs):
        if doctype == "Course Lesson":
            assert "body" not in kwargs["fields"] and "content" not in kwargs["fields"]
            assert kwargs["filters"]["course"] == COURSE
            return [{"name": "other-lesson", "course": "other-course"}]
        return original(doctype, **kwargs)
    frappe.get_all = get_all
    with pytest.raises(PermissionError): module._readable_lesson("other-lesson")


def test_optional_egress_disabled(pilot):
    _, _, _, _ = pilot
    module = importlib.import_module("raven_chat_bridge.lms_sync_notify")
    assert module.lms_sync_notify_enabled() is False
    module = importlib.import_module("raven_chat_bridge.identity_retirement")
    assert module.retirement_confirmation_enabled() is False
    module = importlib.import_module("raven_chat_bridge.stream_adapter")
    with pytest.raises(PermissionError): module.configured_relay(connector=lambda *a: None)


def test_valid_signed_callback_outside_scope_cannot_write_or_read(pilot, monkeypatch):
    _, frappe, reads, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    frappe.conf.update(raven_chat_bridge_enabled=True, raven_service_auth_mode="signed")
    frappe.request = types.SimpleNamespace(method="POST", headers={})
    monkeypatch.setattr(events, "verify_frappe_request", lambda **kwargs: None)
    with pytest.raises(PermissionError):
        events._require_callback_request(purpose="native-read", owner_user_id="other@example.invalid", channel_id="thread")
    assert reads == []


def test_other_course_entry_rejects_before_provisioning(pilot, monkeypatch):
    _, _, _, _ = pilot
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    mutations = []
    monkeypatch.setattr(module, "ensure_assistant", lambda: mutations.append("bot"))
    with pytest.raises(PermissionError): module.open_assistant(course="other-course")
    assert mutations == []


def test_handoff_denied_before_marker_write(pilot, monkeypatch):
    _, _, _, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    writes = []
    monkeypatch.setattr(events, "_mark_handoff_pending", lambda *a, **kw: writes.append(1))
    events.enqueue_verified_handoff(channel_id="other", user=USER, question_id="q", question="text")
    assert writes == []


def test_other_student_hook_returns_without_reading_message_text(pilot, monkeypatch):
    _, frappe, reads, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    frappe.conf["raven_chat_bridge_enabled"] = True
    assert events._authorized_thread_bot("other@example.invalid", "thread") is None
    assert reads == []


def test_explicit_false_preserves_shared_nonpilot_behavior(pilot):
    scope, frappe, reads, _ = pilot
    frappe.conf["raven_chat_bridge_pilot_enabled"] = False
    scope.require_channel("another", "unbound")
    assert reads == []


def test_actual_other_student_hook_and_initial_dm_never_read_text_or_mutate(pilot, monkeypatch):
    _, frappe, reads, _ = pilot
    module = importlib.import_module("raven_chat_bridge.events")
    frappe.conf["raven_chat_bridge_enabled"] = True
    mutations = []
    monkeypatch.setattr(module, "_is_text_message", lambda doc: True)
    monkeypatch.setattr(module, "_text", lambda doc: pytest.fail("out of scope text read"))
    monkeypatch.setattr(module, "enqueue_verified_handoff", lambda **kw: mutations.append(1))
    doc = types.SimpleNamespace(owner="other@example.invalid", channel_id="thread", is_bot_message=False)
    module.enqueue_student_message(doc)
    module.enqueue_edited_student_message(doc)
    assert module.initial_dm_bot(doc) is None
    assert reads == [] and mutations == []


def _discovery_identity(pilot, monkeypatch):
    _, frappe, reads, _ = pilot
    frappe.conf.update(raven_chat_bridge_pilot_phase="discovery", raven_chat_bridge_enabled=True, raven_service_auth_mode="signed")
    del frappe.conf["raven_chat_bridge_pilot_course"]
    frappe.request = types.SimpleNamespace(method="POST", headers={})
    events = importlib.import_module("raven_chat_bridge.events")
    reader = importlib.import_module("raven_chat_bridge.native_reader")
    monkeypatch.setattr(events, "verify_frappe_request", lambda **kwargs: None)
    monkeypatch.setattr(reader, "_user_is_enabled", lambda owner: True)
    monkeypatch.setattr(reader, "_student_record", lambda owner: "student")
    original = frappe.get_all
    frappe.get_all = lambda doctype, **kw: ["Student"] if doctype == "Has Role" and kw.get("pluck") else original(doctype, **kw)
    return reader, events


def test_discovery_returns_only_exact_live_enrollment_ids_without_course_or_program(pilot, monkeypatch):
    reader, _ = _discovery_identity(pilot, monkeypatch)
    result = reader.library_identity(lms_access_contract="lms-access-v1", owner_user_id=USER)
    assert result["lms_course_ids"] == [COURSE]
    assert result["program"] is None and result["course_source_ids"] == []
    assert set(result) == {"lms_access_contract", "owner_user_id", "enabled", "has_student_record", "roles", "program", "course_source_ids", "lms_course_ids"}
    assert result["lms_access_contract"] == "lms-access-v1"
    scope, _, _, _ = pilot
    with pytest.raises(PermissionError): scope.require_identity(USER, bootstrap=True)
    with pytest.raises(PermissionError): scope.require_lms()
    with pytest.raises(PermissionError): scope.require_channel(USER, "thread")


def test_discovery_invalid_signature_reads_no_enrollment(pilot, monkeypatch):
    reader, events = _discovery_identity(pilot, monkeypatch)
    monkeypatch.setattr(events, "verify_frappe_request", lambda **kw: (_ for _ in ()).throw(events.BridgeServiceAuthError("bad")))
    with pytest.raises(PermissionError): reader.library_identity(lms_access_contract="lms-access-v1", owner_user_id=USER)
    assert pilot[2] == []


def test_discovery_other_owner_reads_nothing(pilot, monkeypatch):
    reader, _ = _discovery_identity(pilot, monkeypatch)
    with pytest.raises(PermissionError): reader.library_identity(lms_access_contract="lms-access-v1", owner_user_id="other@example.invalid")
    assert pilot[2] == []


def test_discovery_development_token_cannot_grant_access(pilot, monkeypatch):
    reader, _ = _discovery_identity(pilot, monkeypatch)
    frappe = pilot[1]
    frappe.conf.update(raven_service_auth_mode="development", raven_chat_callback_token="x" * 32)
    frappe.request.headers = {"X-Raven-Callback-Token": "x" * 32}
    with pytest.raises(PermissionError): reader.library_identity(lms_access_contract="lms-access-v1", owner_user_id=USER)
    assert pilot[2] == []


def test_discovery_enrollment_overflow_denies(pilot, monkeypatch):
    reader, _ = _discovery_identity(pilot, monkeypatch)
    frappe = pilot[1]
    original = frappe.get_all
    frappe.get_all = lambda doctype, **kw: [{"member": USER, "course": COURSE}] * (kw["limit"] + 1) if doctype == "LMS Enrollment" else original(doctype, **kw)
    with pytest.raises(ValueError): reader.library_identity(lms_access_contract="lms-access-v1", owner_user_id=USER)


def test_catalog_cursor_remains_course_filtered_and_exact(pilot):
    _, frappe, _, _ = pilot
    module = importlib.import_module("raven_chat_bridge.lms_read")
    original = frappe.get_all
    def get_all(doctype, **kw):
        if doctype == "Course Lesson":
            assert ["course", "=", COURSE] in kw["filters"]
            assert ["name", ">", "cursor"] in kw["filters"]
            assert not {"content", "body"}.intersection(kw["fields"])
            return [{"name": "foreign", "course": COURSE.upper()}, {"name": "local", "course": COURSE}]
        return original(doctype, **kw)
    frappe.get_all = get_all
    assert module._scan("Course Lesson", "cursor") == [{"name": "local", "course": COURSE}]


def test_foreign_file_never_reads_body_or_disk_bytes(pilot, monkeypatch):
    _, frappe, _, _ = pilot
    module = importlib.import_module("raven_chat_bridge.lms_read")
    original = frappe.get_all
    def get_all(doctype, **kw):
        if doctype == "File":
            return [{"name": "foreign-file", "file_url": "/private/files/foreign.pdf", "attached_to_doctype": "Course Lesson", "attached_to_name": "foreign-lesson", "attached_to_field": "content"}]
        if doctype == "Course Lesson":
            assert kw["filters"]["course"] == COURSE
            if kw.get("pluck"): return []
            assert not {"content", "body"}.intersection(kw["fields"])
            return [{"name": "foreign-lesson", "course": "another-course"}]
        return original(doctype, **kw)
    frappe.get_all = get_all
    monkeypatch.setattr("builtins.open", lambda *a, **kw: pytest.fail("foreign file bytes opened"))
    with pytest.raises(PermissionError): module._authorized_file_path("foreign-file")


@pytest.mark.parametrize("method,kwargs", [
    ("lms_catalog", {}),
    ("lms_lesson_content", {"lesson": "lesson"}),
    ("lms_file", {"file": "file", "offset": 0, "length": 1, "expected_digest": "a" * 64, "expected_size": 1}),
])
def test_lms_invalid_signature_performs_no_pilot_user_or_enrollment_reads(pilot, monkeypatch, method, kwargs):
    _, frappe, reads, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    module = importlib.import_module("raven_chat_bridge.lms_read")
    frappe.conf.update(raven_chat_bridge_enabled=True, raven_service_auth_mode="signed", raven_chat_bridge_lms_sync_principal="lms-sync@service.invalid")
    frappe.request = types.SimpleNamespace(method="POST", headers={})
    monkeypatch.setattr(events, "verify_frappe_request", lambda **kw: (_ for _ in ()).throw(events.BridgeServiceAuthError("bad")))
    with pytest.raises(PermissionError): getattr(module, method)(owner_user_id="lms-sync@service.invalid", **kwargs)
    assert reads == []


def _signed_lms(pilot, monkeypatch):
    _, frappe, _, _ = pilot
    events = importlib.import_module("raven_chat_bridge.events")
    module = importlib.import_module("raven_chat_bridge.lms_read")
    frappe.conf.update(raven_chat_bridge_enabled=True, raven_service_auth_mode="signed", raven_chat_bridge_lms_sync_principal="lms-sync@service.invalid")
    frappe.request = types.SimpleNamespace(method="POST", headers={})
    frappe.db.exists = lambda doctype, filters: doctype != "User"
    monkeypatch.setattr(events, "verify_frappe_request", lambda **kw: None)
    return module


@pytest.mark.parametrize("count", [0, 1, 50])
def test_catalog_live_enrollment_queries_constant_per_invocation(pilot, monkeypatch, count):
    module = _signed_lms(pilot, monkeypatch)
    _, frappe, reads, _ = pilot
    original = frappe.get_all
    def get_all(doctype, **kw):
        if doctype == "LMS Course" and "title" in kw.get("fields", []): return []
        if doctype == "Course Chapter": return []
        if doctype == "Course Lesson": return [{"name": f"lesson-{i}", "course": COURSE} for i in range(count)]
        return original(doctype, **kw)
    frappe.get_all = get_all
    monkeypatch.setattr(module, "_Tree", lambda: types.SimpleNamespace(prepare=lambda *a: None, node=lambda kind, row: row))
    assert len(module.lms_catalog(owner_user_id="lms-sync@service.invalid")["items"]) == count
    assert sum(doctype == "LMS Enrollment" for doctype, _ in reads) == 1
    assert sum(doctype == "User" for doctype, _ in reads) == 1
    assert pilot[0]._REQUEST_SCOPE.get() is None


def test_request_snapshot_resets_on_exception_and_next_request_rechecks_revocation(pilot):
    scope, _, reads, enrolled = pilot
    @scope.request_boundary
    def endpoint(fail=False):
        first = scope.scope()
        for _ in range(50): assert scope.scope() is first
        with pytest.raises(TypeError): first["course"] = "foreign"
        if fail: raise RuntimeError("failure")
    with pytest.raises(RuntimeError): endpoint(True)
    assert scope._REQUEST_SCOPE.get() is None
    assert sum(kind == "LMS Enrollment" for kind, _ in reads) == 1
    enrolled[0] = False
    with pytest.raises(PermissionError): endpoint()
    assert sum(kind == "LMS Enrollment" for kind, _ in reads) == 2
    assert scope._REQUEST_SCOPE.get() is None


def test_nested_invocation_restores_outer_snapshot_and_different_site_rejects(pilot):
    scope, frappe, reads, _ = pilot
    @scope.request_boundary
    def inner(): return scope.scope()
    @scope.request_boundary
    def outer():
        before = scope.scope()
        assert inner() is not before
        assert scope.scope() is before
        frappe.local.site = "different.invalid"
        with pytest.raises(PermissionError): inner()
        assert scope.scope() is before
    outer()
    assert sum(kind == "LMS Enrollment" for kind, _ in reads) == 2
    assert scope._REQUEST_SCOPE.get() is None
    with pytest.raises(PermissionError): inner()


def test_cached_discovery_does_not_grant_content_access(pilot):
    scope, frappe, _, _ = pilot
    frappe.conf["raven_chat_bridge_pilot_phase"] = "discovery"
    @scope.request_boundary
    def endpoint():
        scope.require_identity(USER, discovery=True)
        with pytest.raises(PermissionError): scope.require_lms()
        with pytest.raises(PermissionError): scope.require_identity("another", discovery=True)
    endpoint()


@pytest.mark.parametrize("count", [1, 40])
def test_linked_file_candidates_reuse_one_live_scope_per_endpoint(pilot, monkeypatch, count):
    module = _signed_lms(pilot, monkeypatch)
    _, frappe, reads, _ = pilot
    original = frappe.get_all
    def get_all(doctype, **kw):
        if doctype == "File": return [{"name": "linked-file", "file_url": "/private/files/test.pdf"}]
        if doctype == "Course Lesson":
            assert kw["filters"]["course"] == COURSE
            if kw.get("pluck"): return [f"lesson-{i}" for i in range(count)]
            return [{"name": kw["filters"]["name"], "course": COURSE, "chapter": "chapter"}]
        return original(doctype, **kw)
    frappe.get_all = get_all
    monkeypatch.setattr(module, "_Tree", lambda: types.SimpleNamespace(prepare=lambda *a: None, lesson_place=lambda row: ("chapter", 1, COURSE)))
    monkeypatch.setattr(module, "_lesson_attachments", lambda *a, **kw: [])
    with pytest.raises(PermissionError): module.lms_file(owner_user_id="lms-sync@service.invalid", file="linked-file", offset=0, length=1, expected_digest="a" * 64, expected_size=1)
    assert sum(doctype == "LMS Enrollment" for doctype, _ in reads) == 1
    assert scope_context_cleared(pilot)


def scope_context_cleared(pilot):
    return pilot[0]._REQUEST_SCOPE.get() is None


@pytest.mark.parametrize("count", [0, 40])
def test_lesson_attachment_count_does_not_repeat_live_enrollment_queries(pilot, monkeypatch, count):
    from datetime import datetime, timezone
    module = _signed_lms(pilot, monkeypatch)
    _, frappe, reads, _ = pilot
    original = frappe.get_all
    urls = [f"/private/files/file-{i}.pdf" for i in range(count)]
    def get_all(doctype, **kw):
        if doctype == "Course Lesson":
            return [{"name": "lesson", "course": COURSE, "chapter": "chapter", "modified": datetime.now(timezone.utc), "body": " ".join(urls)}]
        if doctype == "File":
            if "file_url" not in kw["filters"]: return []
            return [{"name": f"file-{i}", "file_url": url} for i, url in enumerate(urls)]
        return original(doctype, **kw)
    frappe.get_all = get_all
    monkeypatch.setattr(module, "_Tree", lambda: types.SimpleNamespace(prepare=lambda *a: None, lesson_place=lambda row: ("chapter", 1, COURSE)))
    monkeypatch.setattr(module, "_attachment", lambda row: ({"file": row["name"], "size": 1}, "synthetic-path"))
    monkeypatch.setattr(module, "_sha256_file", lambda *a: "0" * 64)
    result = module.lms_lesson_content(owner_user_id="lms-sync@service.invalid", lesson="lesson")
    assert len(result["attachments"]) == count
    assert sum(kind == "LMS Enrollment" for kind, _ in reads) == 1
    assert pilot[0]._REQUEST_SCOPE.get() is None


@pytest.mark.parametrize("pilot_enabled", [True, False])
def test_identity_actual_producer_handshake_is_required_and_echoed_in_both_paths(pilot, monkeypatch, pilot_enabled):
    reader, _ = _discovery_identity(pilot, monkeypatch)
    f = pilot[1]
    if not pilot_enabled:
        f.conf["raven_chat_bridge_pilot_enabled"] = False
        # This nonpilot fixture has an LMS identity without Education records.
        monkeypatch.setattr(reader, "_student_record", lambda owner: None)
        original_get_all = f.get_all
        # Nonpilot enrollment uses Frappe pluck='course', unlike pilot scope rows.
        monkeypatch.setattr(f, "get_all", lambda kind, **kw: [COURSE]
                            if kind == "LMS Enrollment" and kw.get("pluck") == "course"
                            else original_get_all(kind, **kw))
    with pytest.raises(PermissionError): reader.library_identity(owner_user_id=USER)
    with pytest.raises(PermissionError): reader.library_identity(owner_user_id=USER, lms_access_contract="old-contract")
    response = reader.library_identity(owner_user_id=USER, lms_access_contract="lms-access-v1")
    assert "lms_access_contract" in response
    assert response["lms_access_contract"] == "lms-access-v1"
    assert response["owner_user_id"] == USER
    assert response["lms_course_ids"] == [COURSE]
