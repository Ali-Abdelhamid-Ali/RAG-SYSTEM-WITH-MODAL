"""Public bridge operations with native ownership checks and bounded external ports.

Frappe rows are synthetic. Production owner/thread/source validators run unchanged;
only FastAPI HTTP, signature issuance and the Unix socket are external test ports.
No live site, GPU, native queue, or database is used.
"""
from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import importlib
import json
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

BRIDGE = Path(__file__).resolve().parents[4] / "bridge"
OWNER = "synthetic.student@example.invalid"
PEER = "synthetic.peer@example.invalid"
COURSE = "lms-course/" + "a" * 64


class NativeSite:
    """Only owned fixture rows satisfy the production native authorization chain."""
    def __init__(self, monkeypatch):
        for name in tuple(sys.modules):
            if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
                monkeypatch.delitem(sys.modules, name, raising=False)
        frappe = ModuleType("frappe")
        frappe.conf = {"raven_chat_bridge_enabled": True, "raven_chat_bridge_student_roles": ["Student"],
            "raven_service_auth_mode": "signed", "raven_chat_service_url": "https://api.example.invalid",
            "raven_chat_stream_control_socket": "/tmp/synthetic-relay.sock"}
        frappe.local, frappe.session = NS(site="synthetic.test"), NS(user=OWNER)
        frappe.PermissionError, frappe.ValidationError = PermissionError, ValueError
        frappe.whitelist = lambda **kwargs: lambda function: function
        frappe.utils = NS(strip_html_tags=lambda text: re.sub(r"<[^>]*>", "", text))
        frappe.get_installed_apps = lambda: []
        self.enabled, self.student, self.roles = True, True, {"Student"}
        self.members = {("parent", "student-raven")}
        self.permissions = {"parent", "thread"}
        self.docs = {
            ("Raven Bot", "student-bot"): NS(name="student-bot", student_user=OWNER,
                raven_user="bot-raven", model_provider="Local LLM", is_ai_bot=True),
            ("Raven Channel", "parent"): NS(name="parent", is_thread=False, is_direct_message=True,
                dm_user_1="student-raven", dm_user_2="bot-raven"),
            ("Raven Channel", "thread"): NS(name="thread", is_thread=True, is_ai_thread=True,
                is_dm_thread=True, thread_bot="student-bot", channel_name="root"),
            ("Raven Channel", "foreign-thread"): NS(name="foreign-thread", is_thread=True,
                is_ai_thread=True, is_dm_thread=True, thread_bot="peer-bot", channel_name="foreign-root"),
            ("Raven Message", "root"): NS(name="root", channel_id="parent", owner=OWNER,
                is_bot_message=False, message_type="Text", text="<p>Synthetic question</p>",
                creation=datetime(2026, 10, 20, tzinfo=UTC), rag_chat_source_revision=2,
                rag_chat_handoff_channel_id="thread", rag_chat_handoff_state="accepted",
                rag_chat_handoff_attempts=1),
        }
        self.query_log, self.signatures, self.http, self.ipc = [], [], [], []
        frappe.db = self
        frappe.get_doc = lambda doctype, name: self.docs[(doctype, name)]
        frappe.get_all = self.get_all
        frappe.has_permission = lambda doctype, operation, channel, **kwargs: channel in self.permissions
        frappe.get_meta = lambda doctype: NS(has_field=lambda field: True)
        monkeypatch.setitem(sys.modules, "frappe", frappe)
        monkeypatch.syspath_prepend(str(BRIDGE))
        self.events = importlib.import_module("raven_chat_bridge.events")
        self.library = importlib.import_module("raven_chat_bridge.library_actions")
        self.stream = importlib.import_module("raven_chat_bridge.stream_adapter")
        self.provisioning = importlib.import_module("raven_chat_bridge.provisioning")
        self.frappe = frappe
        self.docs[("Raven Message", "root")].rag_chat_job_id = self.events._job_identifier("thread", "root", 2)
        self.custom_fields = {(spec.get("dt", "Raven Message"), spec["fieldname"]): dict(spec, read_only=1, hidden=1)
            for spec in (*self.provisioning._LIBRARY_SELECTION_FIELDS, *self.provisioning._handoff_field_specs())}
        self.facts = {str(uuid4()): {"kind": "preference", "fact": "Synthetic owned memory"}}
        self.resources = {"owned-resource": {"owner": OWNER, "state": "active"},
                          "peer-resource": {"owner": PEER, "state": "active"}}
        self.job_status, self.title = "uncertain", "Study assistant"
        self.override_response = None
        monkeypatch.setattr(self.events, "signed_headers", self.sign)
        monkeypatch.setattr(self.library, "signed_headers", self.sign)
        for method in ("get", "post", "patch", "delete"):
            monkeypatch.setattr(self.events.requests, method,
                lambda url, _method=method, **kwargs: self.request(_method.upper(), url, **kwargs))
        monkeypatch.setattr(self.library.requests, "request", self.request)
        relay = importlib.import_module("raven_chat_bridge.stream_relay")
        self.ipc_response = {"status": "accepted"}
        self.ipc_connect_error = False
        site = self
        class Socket:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def settimeout(self, timeout): assert timeout == 1.0
            def connect(self, path):
                assert path == "/tmp/synthetic-relay.sock"
                if site.ipc_connect_error: raise OSError("synthetic unavailable socket")
            def sendall(self, data): site.ipc.append(json.loads(data))
            def recv(self, maximum):
                assert maximum == 128
                return json.dumps(site.ipc_response).encode()
        monkeypatch.setattr(relay.socket, "socket", lambda *args: Socket())

    def get_value(self, doctype, name, field, **kwargs):
        if doctype == "User": return int(self.enabled) if name == OWNER else 0
        if doctype == "Raven User":
            if isinstance(name, dict): return "student-raven" if name.get("user") == OWNER else None
            return {"type": "Bot", "bot": "student-bot", "enabled": 1} if name == "bot-raven" else None
        if doctype == "Raven Bot": return "student-bot" if name.get("student_user") == OWNER else None
        if doctype == "Custom Field": return self.custom_fields.get((name["dt"], name["fieldname"]))
        if doctype == "Raven Message": return getattr(self.docs[(doctype, name)], field, None)
        if doctype == "Raven Channel": return getattr(self.docs[(doctype, name)], field, None)
        raise AssertionError((doctype, name, field))

    def exists(self, doctype, filters):
        if doctype == "Student": return self.student and filters == {"user": OWNER}
        assert doctype == "Raven Channel Member"
        return (filters["channel_id"], filters["user_id"]) in self.members

    def get_all(self, doctype, **kwargs):
        self.query_log.append((doctype, kwargs))
        if doctype == "Has Role": return list(self.roles) if kwargs["filters"]["parent"] == OWNER else []
        assert doctype == "Raven Message"
        rows = [dict(vars(doc)) for (kind, _), doc in self.docs.items() if kind == doctype]
        def match(row):
            for key, value in kwargs.get("filters", {}).items():
                if isinstance(value, list) and value[0] == "in":
                    if row.get(key) not in value[1]: return False
                elif row.get(key) != value: return False
            return True
        rows = [row for row in rows if match(row)]
        rows.sort(key=lambda row: row.get("creation", datetime(2000, 1, 1, tzinfo=UTC)), reverse=True)
        rows = rows[:kwargs.get("limit_page_length", 100)]
        return [row[kwargs["pluck"]] for row in rows] if "pluck" in kwargs else rows

    def sign(self, **kwargs):
        assert kwargs["site"] == "synthetic.test" and kwargs["owner_user_id"] == OWNER
        assert kwargs["channel_id"] == "thread"
        assert kwargs["purpose"].value in {"jobs", "chat-metadata", "library"}
        self.signatures.append(kwargs)
        return {"signature": "synthetic-signed-boundary"}

    def request(self, method, url, **kwargs):
        signed = self.signatures[-1]
        assert (signed["method"], signed["url"], signed["body"]) == (method, url, kwargs["data"])
        assert kwargs["headers"]["signature"] == "synthetic-signed-boundary"
        assert kwargs["allow_redirects"] is False and kwargs["verify"] is True
        assert kwargs["timeout"] == ((10, 45) if signed["purpose"].value == "library" else (10, 20))
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "api.example.invalid"
        payload = json.loads(kwargs["data"]) if kwargs["data"] else None
        query = parse_qs(parsed.query)
        self.http.append((method, parsed.path, query, payload, signed["purpose"].value))
        if self.override_response is not None:
            status, body = self.override_response
            return NS(status_code=status, json=lambda: body)
        status = 200
        chat = "/v1/chats/" + self.events._canonical_chat_locator("thread")
        if parsed.path == "/v1/raven/jobs/status":
            assert method == "POST" and signed["purpose"].value == "jobs"
            assert payload == {"owner_user_id": OWNER, "channel_id": "thread", "question_message_id": "root", "source_revision": 2}
            body = {"job_id": self.docs[("Raven Message", "root")].rag_chat_job_id, "status": self.job_status}
        elif parsed.path == "/v1/raven/jobs/cancel-uncertain":
            assert method == "POST" and signed["purpose"].value == "jobs" and self.job_status == "uncertain"
            assert payload == {"owner_user_id": OWNER, "channel_id": "thread", "question_message_id": "root", "source_revision": 2}
            self.job_status = "cancelled"
            body = {"status": "cancelled", "job_id": self.docs[("Raven Message", "root")].rag_chat_job_id}
        elif parsed.path == chat:
            assert signed["purpose"].value == "chat-metadata"
            if method == "PATCH":
                assert set(payload) == {"title"}
                self.title = payload["title"]
            else: assert method == "GET" and payload is None
            body = {"chat_id": chat.rsplit("/", 1)[1], "title": self.title, "title_source": "manual"}
        elif parsed.path == chat + "/memory/facts":
            assert method == "GET" and signed["purpose"].value == "chat-metadata" and payload is None
            body = {"facts": [{"id": key, **value} for key, value in self.facts.items()]}
        elif parsed.path.startswith(chat + "/memory/facts/"):
            assert method == "DELETE" and signed["purpose"].value == "chat-metadata" and payload is None
            fact_id = parsed.path.rsplit("/", 1)[1]
            if fact_id in self.facts:
                del self.facts[fact_id]
                body = {"status": "deleted"}
            else: status, body = 404, {"detail": "synthetic private upstream detail"}
        elif parsed.path == "/v1/data/library/tree":
            assert method == "GET" and signed["purpose"].value == "library" and payload is None
            assert query == {"course_ref": [COURSE]}
            body = {"items": [{"ref": "lesson-alias", "title": "Synthetic lesson"}]}
        elif parsed.path == "/v1/data/my-files":
            assert method == "GET" and signed["purpose"].value == "library" and payload is None
            assert query == {"course_ref": [COURSE], "limit": ["10"], "cursor": ["next cursor / العربية"]}
            body = {"items": [{"resource_id": key} for key, value in self.resources.items() if value["owner"] == OWNER],
                    "next_cursor": None, "total": 1}
        elif parsed.path.startswith("/v1/data/my-files/"):
            assert method == "DELETE" and signed["purpose"].value == "library" and payload is None
            resource = self.resources[parsed.path.rsplit("/", 1)[1]]
            if resource["owner"] != OWNER: status, body = 403, {"detail": "peer resource secret"}
            else:
                resource["state"] = "deletion_pending"
                status, body = 202, {"job_id": "cleanup-job", "status": "pending"}
        else: raise AssertionError((method, parsed.path, query, payload))
        return NS(status_code=status, json=lambda: body)


@pytest.fixture
def site(monkeypatch):
    return NativeSite(monkeypatch)


def test_cancel_uncertain_handoff_cancels_only_the_verified_revision_and_never_submits_generation(site):
    assert site.events.cancel_uncertain_handoff("thread", "root")["status"] == "cancelled"
    assert site.job_status == "cancelled"
    assert [entry[1] for entry in site.http] == ["/v1/raven/jobs/status", "/v1/raven/jobs/cancel-uncertain"]
    with pytest.raises(ValueError, match="only an uncertain"):
        site.events.cancel_uncertain_handoff("thread", "root")
    assert sum(entry[1].endswith("cancel-uncertain") for entry in site.http) == 1


@pytest.mark.parametrize("status", ["queued", "generating", "delivered", "unavailable"])
def test_cancel_uncertain_handoff_does_not_cancel_other_job_states(site, status):
    site.job_status = status
    with pytest.raises(ValueError, match="only an uncertain"):
        site.events.cancel_uncertain_handoff("thread", "root")
    assert len(site.http) == 1 and site.http[0][1].endswith("/status")


def test_cancel_uncertain_handoff_rejects_foreign_source_before_status_or_write(site):
    site.docs[("Raven Message", "root")].owner = PEER
    with pytest.raises(PermissionError, match="not in this student thread"):
        site.events.cancel_uncertain_handoff("thread", "root")
    assert site.http == []


def test_forget_memory_fact_uses_canonical_owner_chat_and_removes_only_requested_fact(site):
    fact_id = next(iter(site.facts))
    assert site.events.forget_memory_fact("thread", fact_id) == {"status": "deleted"}
    assert site.facts == {} and site.http[-1][0] == "DELETE"
    with pytest.raises(ValueError, match="memory fact ID"):
        site.events.forget_memory_fact("thread", "../not-a-uuid")
    assert len(site.http) == 1
    with pytest.raises(ValueError, match="rejected") as error:
        site.events.forget_memory_fact("thread", fact_id)
    assert "private upstream" not in str(error.value)


def test_rename_chat_updates_only_the_owner_title_and_preserves_native_root(site):
    title = "د" * 127
    assert site.events.rename_chat("thread", "  " + title + "  ")["title"] == title
    assert site.title == title and site.docs[("Raven Channel", "thread")].channel_name == "root"
    with pytest.raises(ValueError, match="title"):
        site.events.rename_chat("thread", "د" * 128)
    assert len(site.http) == 1


def test_get_assistant_panel_filters_native_rows_and_refreshes_accepted_uncertain_status(site):
    root = site.docs[("Raven Message", "root")]
    root.text = "<p>" + "Synthetic question " * 20 + "</p>"
    for name, changes in (("foreign", {"owner": PEER}), ("bot", {"is_bot_message": True}), ("file", {"message_type": "File"})):
        site.docs[("Raven Message", name)] = NS(**(vars(root) | {"name": name} | changes))
    panel = site.events.get_assistant_panel("thread")
    assert panel["managed"] is True and panel["chat"]["title"] == site.title
    assert panel["facts"][0]["fact"] == "Synthetic owned memory"
    assert len(panel["handoffs"]) == 1
    observed = panel["handoffs"][0]
    assert observed["name"] == "root" and observed["rag_chat_handoff_state"] == "uncertain"
    assert len(observed["question_preview"]) <= 160 and observed["question_preview"].endswith("…")
    assert observed["created_at"] == "2026-10-20T00:00:00Z"
    assert panel["library_course_ref"] is None and panel["library_selection"] is None
    query = [kwargs for doctype, kwargs in site.query_log if doctype == "Raven Message"][-1]
    assert query["limit_page_length"] == 10 and query["filters"]["rag_chat_handoff_channel_id"] == "thread"
    assert [entry[1].split("/")[-1] for entry in site.http] == [site.events._canonical_chat_locator("thread"), "facts", "status"]


def test_get_assistant_panel_parent_dm_has_initial_metadata_without_history_or_remote_requests(site):
    panel = site.events.get_assistant_panel("parent")
    assert panel["managed"] and panel["initial_library_chat"]
    assert panel["facts"] == [] and panel["handoffs"] == [] and site.http == []


@pytest.mark.parametrize("action", ["forget", "rename", "cancel", "tree", "files", "delete"])
def test_public_operations_recheck_native_parent_membership_before_any_remote_effect(site, action):
    site.members.clear()  # Raven's positive permission result remains cached.
    calls = {
        "forget": lambda: site.events.forget_memory_fact("thread", next(iter(site.facts))),
        "rename": lambda: site.events.rename_chat("thread", "New title"),
        "cancel": lambda: site.events.cancel_uncertain_handoff("thread", "root"),
        "tree": lambda: site.library.library_tree("thread", COURSE),
        "files": lambda: site.library.library_private_files("thread", COURSE),
        "delete": lambda: site.library.delete_private_library_file("thread", "owned-resource"),
    }
    with pytest.raises(PermissionError): calls[action]()
    assert site.http == [] and site.signatures == []


def test_foreign_panel_is_unmanaged_and_has_no_remote_metadata(site):
    assert site.events.get_assistant_panel("foreign-thread") == {"managed": False}
    assert site.http == []


def test_library_tree_and_private_files_use_owner_library_purpose_and_bounded_query(site):
    assert site.library.library_tree("thread", COURSE) == {"items": [{"ref": "lesson-alias", "title": "Synthetic lesson"}]}
    files = site.library.library_private_files("thread", COURSE, cursor="next cursor / العربية", limit=10)
    assert files == {"items": [{"resource_id": "owned-resource"}], "next_cursor": None, "total": 1}
    for value in (True, 0, 101, "10"):
        with pytest.raises(ValueError, match="limit"):
            site.library.library_private_files("thread", COURSE, limit=value)
    with pytest.raises(ValueError, match="cursor"):
        site.library.library_private_files("thread", COURSE, cursor="x" * 513)
    assert len(site.http) == 2


def test_delete_private_library_file_preserves_deferred_cleanup_boundary_and_denies_peer_resource(site):
    assert site.library.delete_private_library_file("thread", "owned-resource") == {"job_id": "cleanup-job", "status": "pending"}
    assert site.resources["owned-resource"]["state"] == "deletion_pending"  # no claim of completed vector cleanup
    with pytest.raises(ValueError, match="not accepted") as error:
        site.library.delete_private_library_file("thread", "peer-resource")
    assert site.resources["peer-resource"]["state"] == "active" and "secret" not in str(error.value)


def test_library_request_rejects_redirect_and_invalid_receipt_without_returning_upstream_content(site):
    for response in ((302, {"detail": "secret"}), (200, ["not an object"])):
        site.override_response = response
        with pytest.raises(ValueError): site.library.library_tree("thread", COURSE)


def test_subscribe_active_streams_empty_jobs_returns_requested_without_ipc_registration(site):
    site.docs[("Raven Message", "root")].rag_chat_handoff_state = "delivered"
    assert site.stream.subscribe_active_streams("thread") == {"status": "requested", "job_ids": []}
    assert site.ipc == [] and site.http == []
    query = [kwargs for doctype, kwargs in site.query_log if doctype == "Raven Message"][-1]
    assert query["filters"]["owner"] == OWNER and query["limit_page_length"] == 4


def test_subscribe_active_streams_derives_native_revision_and_registers_exact_local_ipc(site):
    result = site.stream.subscribe_active_streams("thread")
    job_id = site.events._job_identifier("thread", "root", 2)
    assert result == {"status": "requested", "job_ids": [job_id]}
    assert len(site.ipc) == 1 and site.http == []
    command = site.ipc[0]
    assert {key: command[key] for key in ("action", "job_id", "site", "owner_user_id", "channel_id", "question_message_id", "bot_id", "source_revision", "question_digest")} == {
        "action": "subscribe", "job_id": job_id, "site": "synthetic.test", "owner_user_id": OWNER,
        "channel_id": "thread", "question_message_id": "root", "bot_id": "student-bot", "source_revision": 2,
        "question_digest": sha256(b"Synthetic question").hexdigest()}
    # The IPC receipt proves registration only; no model request, token,
    # websocket frame, or student-facing realtime event is produced here.


@pytest.mark.parametrize("failure", ["membership", "role", "ipc_rejected", "ipc_unavailable"])
def test_subscribe_active_streams_denials_never_report_registered_jobs(site, failure):
    if failure == "membership": site.members.clear()
    elif failure == "role": site.roles.clear()
    elif failure == "ipc_rejected": site.ipc_response = {"status": "rejected"}
    else: site.ipc_connect_error = True
    with pytest.raises((PermissionError, site.stream.StreamRelayError)):
        site.stream.subscribe_active_streams("thread")
    if failure in {"membership", "role", "ipc_unavailable"}: assert site.ipc == []
    assert site.http == []
