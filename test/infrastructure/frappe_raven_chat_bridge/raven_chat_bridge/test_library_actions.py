"""Session-only library bridge actions without a live Frappe site or API."""
from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

_BRIDGE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _module(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {}
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.session = types.SimpleNamespace(user="student@example.invalid")
    frappe.whitelist = lambda **_kwargs: lambda fn: fn
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE))
    return importlib.import_module("raven_chat_bridge.library_actions")


def test_private_file_staging_reads_only_owned_private_raven_file_and_signs_exact_multipart(monkeypatch):
    module = _module(monkeypatch)
    source = types.SimpleNamespace(
        name="message-file", owner="student@example.invalid", channel_id="thread-a", is_bot_message=False,
        message_type="File", file="/private/files/notes.txt", rag_library_course_ref="course/" + "a" * 64,
    )
    file_doc = types.SimpleNamespace(
        owner="student@example.invalid", is_private=1, attached_to_doctype="Raven Message",
        attached_to_name="message-file", file_name="notes.txt",
        get_content=lambda: b"private notes",
    )
    module.frappe.get_doc = lambda doctype, key: source if doctype == "Raven Message" else file_doc
    monkeypatch.setattr(module, "library_session_owner", lambda channel: "student@example.invalid")
    sent: dict[str, object] = {}
    monkeypatch.setattr(module, "_service_url", lambda: "http://rag-chat-api:8080")
    monkeypatch.setattr(module, "service_purpose", lambda name: name)
    monkeypatch.setattr(module, "signed_headers", lambda **kwargs: sent.update(kwargs) or {"signature": "safe"})
    module.requests.request = lambda method, url, headers, data, timeout, allow_redirects, verify: types.SimpleNamespace(
        status_code=202, json=lambda: {"job_id": "job-a", "status": "pending"}
    )

    result = module.stage_private_library_file("thread-a", "message-file", "course/" + "a" * 64)

    assert result == {"job_id": "job-a", "status": "pending"}
    assert sent["purpose"] == "library"
    assert sent["owner_user_id"] == "student@example.invalid"
    body = sent["body"]
    assert isinstance(body, bytes) and b"private notes" in body and b"course/" in body


def test_private_file_staging_rejects_foreign_or_public_attachment_before_any_signed_request(monkeypatch):
    module = _module(monkeypatch)
    source = types.SimpleNamespace(
        name="message-file", owner="other@example.invalid", channel_id="thread-a", is_bot_message=False,
        message_type="File", file="/private/files/notes.txt",
    )
    module.frappe.get_doc = lambda *_args: source
    monkeypatch.setattr(module, "library_session_owner", lambda channel: "student@example.invalid")
    monkeypatch.setattr(module, "signed_headers", lambda **_kwargs: pytest.fail("foreign attachment must not be signed"))

    with pytest.raises(PermissionError):
        module.stage_private_library_file("thread-a", "message-file", "course/" + "a" * 64)


def test_library_json_actions_derive_owner_and_never_return_remote_error_body(monkeypatch):
    module = _module(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda channel: "student@example.invalid")
    monkeypatch.setattr(module, "_service_url", lambda: "http://rag-chat-api:8080")
    monkeypatch.setattr(module, "service_purpose", lambda name: name)
    monkeypatch.setattr(module, "signed_headers", lambda **_kwargs: {"signature": "safe"})
    module.requests.request = lambda *_args, **_kwargs: types.SimpleNamespace(status_code=503, json=lambda: {"detail": "secret upstream"})

    with pytest.raises(ValueError, match="not accepted"):
        module.library_job_status("thread-a", "job-a")


def test_library_actions_use_the_mounted_processes_route_and_only_whitelist_safe_filenames(monkeypatch):
    module = _module(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda _channel: "student@example.invalid")
    monkeypatch.setattr(module, "_service_url", lambda: "http://rag-chat-api:8080")
    monkeypatch.setattr(module, "service_purpose", lambda name: name)
    monkeypatch.setattr(module, "signed_headers", lambda **_kwargs: {"signature": "safe"})
    called: list[str] = []
    module.requests.request = lambda _method, url, **_kwargs: (
        called.append(url) or types.SimpleNamespace(status_code=200, json=lambda: {"job_id": "job-a", "status": "completed", "subject_id": "resource-a", "subject_type": "library_resource"})
    )

    assert module.library_job_status("thread-a", "job-a") == {"job_id": "job-a", "status": "completed", "subject_id": "resource-a", "subject_type": "library_resource"}
    assert called == ["http://rag-chat-api:8080/v1/processes/job-a"]
    assert module._media_type("notes.txt") == "text/plain"
    with pytest.raises(ValueError, match="filename"):
        module._filename(types.SimpleNamespace(file_name='bad".txt'), types.SimpleNamespace(file_name=None))


def test_library_actions_never_follow_a_signed_redirect(monkeypatch):
    module = _module(monkeypatch)
    monkeypatch.setattr(module, "library_session_owner", lambda _channel: "student@example.invalid")
    monkeypatch.setattr(module, "_service_url", lambda: "http://rag-chat-api:8080")
    monkeypatch.setattr(module, "service_purpose", lambda name: name)
    monkeypatch.setattr(module, "signed_headers", lambda **_kwargs: {"signature": "safe"})
    observed: dict[str, object] = {}
    module.requests.request = lambda *_args, **kwargs: (
        observed.update(kwargs) or types.SimpleNamespace(status_code=302, json=lambda: {})
    )

    with pytest.raises(ValueError, match="not accepted"):
        module.library_job_status("thread-a", "job-a")
    assert observed["allow_redirects"] is False
