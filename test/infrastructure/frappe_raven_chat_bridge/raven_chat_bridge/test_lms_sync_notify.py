"""The bridge's LMS change notice (M13, T13): hooks, queueing, signing, failure.

No bench, no Redis, no network: Frappe is stubbed, ``requests.post`` is
captured, and signing uses a temporary mode-0600 library keyring.  The last
test feeds the bridge-signed request into the real API route, so the purpose,
the owner-only claim and the path are proved to agree on both sides.
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import runpy
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote

import pytest

_ROOT = Path(__file__).resolve().parents[4]
_BRIDGE_SOURCE = _ROOT / "infrastructure/frappe_raven_chat_bridge"
_HOOKS = _BRIDGE_SOURCE / "raven_chat_bridge/hooks.py"
_API_AUTHORITY = "rag-chat-api:8080"
_SERVICE_URL = f"http://{_API_AUTHORITY}"
_SITE = "raven.localhost"
_PRINCIPAL = "lms-sync@service.invalid"
_SECRET = b"k" * 32
_CONTENT_HOOK = "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice"
_FILE_HOOK = "raven_chat_bridge.lms_sync_notify.enqueue_lms_file_notice"


def _keyring(path: Path, *, purpose: str) -> None:
    payload = [{
        "key_id": f"{purpose}-key", "purpose": purpose, "site": _SITE,
        "secret": base64.b64encode(_SECRET).decode("ascii"), "status": "active", "not_after": None,
    }]
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def _module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **conf):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {
        "raven_service_auth_mode": "signed",
        "raven_service_auth_environment": "isolated",
        "raven_service_auth_api_authority": _API_AUTHORITY,
        "raven_service_auth_bridge_authority": _SITE,
        "raven_service_auth_replay_redis_url": "redis://replay:6379/0",
        "raven_service_auth_allow_insecure_same_host_http": True,
        "raven_service_auth_outbound_keyring_file": str(tmp_path / "outbound.json"),
        "raven_service_auth_library_keyring_file": str(tmp_path / "library.json"),
        "raven_service_auth_result_keyring_file": str(tmp_path / "result.json"),
        "raven_service_auth_read_keyring_file": str(tmp_path / "read.json"),
        "raven_service_auth_stream_keyring_file": str(tmp_path / "stream.json"),
        "raven_chat_bridge_enabled": True,
        "raven_chat_bridge_lms_sync_principal": _PRINCIPAL,
        "raven_chat_bridge_timezone": "Africa/Cairo",
        **conf,
    }
    frappe.local = types.SimpleNamespace(site=_SITE)
    frappe.flags = types.SimpleNamespace()
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.enqueue = lambda *_args, **_kwargs: None
    # ``lms_read`` (whose name/principal/timestamp rules are reused) decorates
    # its read methods at import.
    frappe.whitelist = lambda *_args, **_kwargs: (lambda function: function)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    # ``_service_url`` is the handoff path's single definition of the API URL
    # rule; the rest of ``events`` is irrelevant here.
    events = types.ModuleType("raven_chat_bridge.events")

    def service_url() -> str:
        value = frappe.conf.get("raven_chat_service_url", _SERVICE_URL)
        if not value:
            raise ValueError("raven_chat_service_url must be configured")
        return value

    events._service_url = service_url
    events._require_callback_request = lambda **_kwargs: None
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    return importlib.import_module("raven_chat_bridge.lms_sync_notify")


def _doc(doctype: str, name: str = "lesson-1", *, in_insert: bool = False, **fields):
    return types.SimpleNamespace(
        doctype=doctype, name=name, modified="2026-10-12 12:30:00.000000",
        flags=types.SimpleNamespace(in_insert=in_insert), **fields,
    )


def _audit(monkeypatch, module) -> list[str]:
    """Capture the module's audit lines (its logger does not propagate)."""

    lines: list[str] = []

    class _Logger:
        def info(self, message, *args):
            lines.append(message % args)

    monkeypatch.setattr(module, "_logger", lambda: _Logger())
    return lines


def _queue(module) -> list[dict]:
    queued: list[dict] = []
    module.frappe.enqueue = lambda path, **kwargs: queued.append({"path": path, **kwargs})
    return queued


# --- hooks.py ----------------------------------------------------------------


def test_the_lms_doctypes_and_lesson_files_are_hooked_to_the_notice() -> None:
    doc_events = runpy.run_path(str(_HOOKS))["doc_events"]

    for doctype in ("LMS Course", "Course Chapter", "Course Lesson"):
        assert doc_events[doctype] == {"after_insert": _CONTENT_HOOK, "on_update": _CONTENT_HOOK, "on_trash": _CONTENT_HOOK}
    assert doc_events["File"] == {"after_insert": _FILE_HOOK, "on_trash": _FILE_HOOK}


# --- the hook ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "doctype, method, event",
    [
        ("Course Lesson", "after_insert", "insert"),
        ("Course Lesson", "on_update", "update"),
        ("Course Chapter", "on_update", "update"),
        ("LMS Course", "on_update", "update"),
        ("LMS Course", "on_trash", "delete"),
    ],
)
def test_a_change_queues_one_notice_after_the_commit(monkeypatch, tmp_path, doctype, method, event) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)

    module.enqueue_lms_content_notice(_doc(doctype), method)

    assert len(queued) == 1
    job = queued[0]
    assert job["path"] == "raven_chat_bridge.lms_sync_notify.post_lms_sync_notice"
    # The commit barrier: a rolled-back save queues nothing.
    assert job["enqueue_after_commit"] is True
    assert job["queue"] == "short"
    assert job["deduplicate"] is True
    assert job["job_id"] == module.notice_job_id(doctype, "lesson-1")
    assert (job["doctype"], job["name"], job["event"]) == (doctype, "lesson-1", event)
    if event == "delete":
        assert job["modified"].endswith("Z")
    else:
        # 12:30 in Cairo (UTC+3 in October 2026) is 09:30 UTC.
        assert job["modified"] == "2026-10-12T09:30:00.000000Z"


def test_the_job_id_is_per_document_not_per_event_and_reveals_no_name(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    module.enqueue_lms_content_notice(_doc("Course Lesson", "anatomy-lesson-7"), "on_update")
    module.enqueue_lms_content_notice(_doc("Course Lesson", "anatomy-lesson-7"), "on_trash")
    module.enqueue_lms_content_notice(_doc("Course Chapter", "anatomy-lesson-7"), "on_update")

    assert queued[0]["job_id"] == queued[1]["job_id"] != queued[2]["job_id"]
    assert all("anatomy" not in job["job_id"] for job in queued)


def test_on_update_during_an_insert_is_skipped(monkeypatch, tmp_path) -> None:
    """Frappe runs ``on_update`` right after ``after_insert``; one notice per insert."""

    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    doc = _doc("Course Lesson", in_insert=True)
    module.enqueue_lms_content_notice(doc, "after_insert")
    module.enqueue_lms_content_notice(doc, "on_update")

    assert [job["event"] for job in queued] == ["insert"]


def test_only_a_file_attached_to_a_course_lesson_is_notified(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)

    module.enqueue_lms_file_notice(_doc("File", "f1a2", attached_to_doctype="Course Lesson"), "after_insert")
    module.enqueue_lms_file_notice(_doc("File", "f1a2", attached_to_doctype="Course Lesson"), "on_trash")
    for other in ("User", "Raven Message", "Course Chapter", None, ""):
        module.enqueue_lms_file_notice(_doc("File", "f9", attached_to_doctype=other), "after_insert")
    module.enqueue_lms_file_notice(_doc("File", "f9"), "after_insert")

    assert [(job["doctype"], job["name"], job["event"]) for job in queued] == [
        ("File", "f1a2", "insert"),
        ("File", "f1a2", "delete"),
    ]


def test_a_doctype_or_method_it_does_not_own_queues_nothing(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    module.enqueue_lms_content_notice(_doc("Raven Message"), "on_update")
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "validate")
    module.enqueue_lms_content_notice(_doc("Course Lesson"), None)
    assert queued == []


@pytest.mark.parametrize(
    "conf",
    [
        {"raven_chat_bridge_enabled": False},
        {"raven_chat_bridge_enabled": "true"},  # a truthy stand-in is not an opt-in
        {"raven_chat_bridge_enabled": 1},
        {"raven_chat_bridge_lms_sync_principal": None},
        {"raven_chat_bridge_lms_sync_principal": "student@example.invalid"},
        {"raven_chat_bridge_lms_sync_principal": _PRINCIPAL + "\n"},
        {"raven_chat_service_url": ""},
    ],
)
def test_it_is_off_unless_enabled_with_a_principal_and_a_url(monkeypatch, tmp_path, conf) -> None:
    module = _module(monkeypatch, tmp_path, **conf)
    queued = _queue(module)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    assert queued == []


@pytest.mark.parametrize("flag", ["in_install", "in_migrate", "in_patch", "in_uninstall", "in_import"])
def test_bulk_operations_queue_nothing(monkeypatch, tmp_path, flag) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    setattr(module.frappe.flags, flag, True)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    assert queued == []


def test_the_hook_never_raises_into_the_universitys_save(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)

    def exploding(*_args, **_kwargs):
        raise RuntimeError("redis is down")

    module.frappe.enqueue = exploding
    lines = _audit(monkeypatch, module)
    # An unusable queue, document, name or configuration is a no-op, never a
    # failed save or delete.
    module.enqueue_lms_content_notice(_doc("Course Lesson", "secret-lesson"), "on_update")
    queued = _queue(module)
    for doc in (None, object(), _doc("Course Lesson", ""), _doc("Course Lesson", " x"), _doc("Course Lesson", "a\nb"),
                _doc("Course Lesson", "x" * 141)):
        module.enqueue_lms_content_notice(doc, "on_update")
        module.enqueue_lms_file_notice(doc, "after_insert")
    module.frappe.conf = None  # a broken site config
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    assert queued == []
    assert any('"outcome":"not_queued"' in line for line in lines)
    assert all("secret-lesson" not in line for line in lines)


def test_an_unconvertible_modified_is_stamped_now_rather_than_dropped(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path, raven_chat_bridge_timezone=None)
    queued = _queue(module)
    before = datetime.now(UTC)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    assert len(queued) == 1
    stamped = datetime.fromisoformat(queued[0]["modified"].replace("Z", "+00:00"))
    assert stamped >= before.replace(microsecond=0)


# --- the background job --------------------------------------------------------


class _Response:
    def __init__(self, status: int = 202) -> None:
        self.status_code = status


def _capture_post(monkeypatch, module, *, response=None, error: Exception | None = None) -> list[dict]:
    sent: list[dict] = []

    def post(url, *, headers, data, timeout, allow_redirects):
        sent.append({"url": url, "headers": headers, "data": data, "timeout": timeout, "redirects": allow_redirects})
        if error is not None:
            raise error
        return response or _Response()

    monkeypatch.setattr(module.requests, "post", post)
    return sent


_NOTICE = {"doctype": "Course Lesson", "name": "lesson-1", "event": "update", "modified": "2026-10-12T09:30:00.000000Z"}


def test_the_job_posts_one_library_admin_owner_only_signed_notice(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module)
    lines = _audit(monkeypatch, module)

    module.post_lms_sync_notice(**_NOTICE)

    assert len(sent) == 1
    request = sent[0]
    assert request["url"] == f"{_SERVICE_URL}/v1/admin/lms-sync/notify"
    assert json.loads(request["data"]) == _NOTICE
    assert request["redirects"] is False
    headers = request["headers"]
    assert headers["x-raven-purpose"] == "library-admin"
    assert unquote(headers["x-chat-owner"]) == _PRINCIPAL
    assert not headers.get("x-raven-channel")
    assert headers["content-digest"] and "Signature" in headers
    assert headers["content-type"] == "application/json"
    assert any('"outcome":"http_202"' in line for line in lines)
    assert all("lesson-1" not in line for line in lines)


def test_an_unreachable_api_is_logged_not_raised(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module, error=module.requests.ConnectionError("refused"))
    lines = _audit(monkeypatch, module)

    module.post_lms_sync_notice(**_NOTICE)

    assert len(sent) == 1  # not retried
    assert any('"outcome":"unreachable"' in line for line in lines)


def test_without_a_library_keyring_nothing_is_sent(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    sent = _capture_post(monkeypatch, module)
    lines = _audit(monkeypatch, module)

    module.post_lms_sync_notice(**_NOTICE)

    assert sent == []
    assert any('"outcome":"unsigned"' in line for line in lines)


def test_a_disabled_bridge_or_a_bad_job_argument_sends_nothing(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module)
    for bad in ({"doctype": "User"}, {"event": "rename"}, {"name": "a\nb"}, {"modified": "2026-10-12 09:30"},
                {"doctype": "File", "event": "update"}):
        module.post_lms_sync_notice(**{**_NOTICE, **bad})
    module.frappe.conf["raven_chat_bridge_enabled"] = False
    module.post_lms_sync_notice(**_NOTICE)
    assert sent == []


def test_the_bridge_signed_notice_is_accepted_by_the_real_api_route(monkeypatch, tmp_path) -> None:
    """The join: the bridge's purpose, claim and path are what the API demands."""

    from scr.integrations.lms_contract import LmsSyncNotice
    from scr.shared.service_auth import ServiceKey, ServicePurpose
    from test.scr.integrations import test_lms_sync_api as api

    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module)
    module.post_lms_sync_notice(**_NOTICE)
    request = sent[0]

    key = ServiceKey(key_id="library-admin-key", purpose=ServicePurpose.LIBRARY_ADMIN, site=_SITE, secret=_SECRET)
    monkeypatch.setattr(api, "LIBRARY_ADMIN_KEY", key)
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", _PRINCIPAL)
    recorder = api._Recorder()
    status, payload = api._drive(api._app(requester=recorder), request["data"], request["headers"])

    assert (status, payload) == (202, {"accepted": True})
    assert recorder.notices == [LmsSyncNotice.model_validate(_NOTICE)]

    # The same bridge request for another principal is refused by the API.
    monkeypatch.setenv("RAVEN_LMS_SYNC_PRINCIPAL", "other-sync@service.invalid")
    module.post_lms_sync_notice(**_NOTICE)
    status, _ = api._drive(api._app(requester=recorder), sent[1]["data"], sent[1]["headers"])
    assert status == 403
