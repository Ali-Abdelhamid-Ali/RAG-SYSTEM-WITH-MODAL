"""The bridge's LMS change notice (M13, T13): hooks, queueing, signing, failure.

No bench, no Redis, no network: Frappe is stubbed, ``requests.post`` is
captured, and signing uses a temporary mode-0600 library keyring.  The last
test feeds the bridge-signed request into the real API route, so the purpose,
the owner-only claim and the path are proved to agree on both sides.
"""

from __future__ import annotations

import ast
import base64
import importlib
import inspect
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
    frappe.db = _Db()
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


class _Callbacks:
    """Frappe's ``CallbackManager``: run in order, and an exception propagates."""

    def __init__(self) -> None:
        self._functions: list = []

    def add(self, function) -> None:
        self._functions.append(function)

    def run(self) -> None:
        while self._functions:
            self._functions.pop(0)()

    def reset(self) -> None:
        self._functions.clear()


class _Db:
    """``frappe.db``: ``commit`` runs ``after_commit``; ``rollback`` clears it."""

    def __init__(self) -> None:
        self.after_commit = _Callbacks()

    def commit(self) -> None:
        self.after_commit.run()

    def rollback(self) -> None:
        self.after_commit.reset()


def _queue(module, *, active: set[str] | None = None) -> list[dict]:
    """Install a ``frappe.enqueue`` with Frappe 16's real signature.

    Copied from ``frappe/utils/background_jobs.py`` (Frappe 16): every named
    parameter is ``enqueue``'s own and never reaches the job; only ``**kwargs``
    does.  A lenient ``lambda path, **kwargs`` stub hid exactly that.  With
    ``active`` it also applies Frappe's dedupe: a ``job_id`` that is queued or
    started is not queued again.
    """

    queued: list[dict] = []

    def enqueue(
        method, queue="default", timeout=None, event=None, is_async=True, job_name=None, now=False,
        enqueue_after_commit=False, *, on_success=None, on_failure=None, at_front=False, job_id=None,
        deduplicate=False, at_front_when_starved=False, **kwargs,
    ):
        kwargs.pop("async", None)
        if deduplicate and active is not None:
            if job_id in active:
                return None
            active.add(job_id)
        queued.append({
            "path": method, "queue": queue, "timeout": timeout, "enqueue_event": event,
            "enqueue_after_commit": enqueue_after_commit, "job_id": job_id, "deduplicate": deduplicate,
            "kwargs": kwargs,
        })
        return None

    module.frappe.enqueue = enqueue
    return queued


def _notice(job: dict) -> dict:
    return job["kwargs"]["notice"]


def _execute(module, job: dict) -> None:
    """What ``execute_job`` does: resolve the method path and call ``method(**kwargs)``."""

    module_path, _, attribute = job["path"].rpartition(".")
    method = getattr(importlib.import_module(module_path), attribute)
    method(**job["kwargs"])


# --- hooks.py ----------------------------------------------------------------


def test_the_lms_doctypes_and_lesson_files_are_hooked_to_the_notice() -> None:
    doc_events = runpy.run_path(str(_HOOKS))["doc_events"]

    for doctype in ("LMS Course", "Course Chapter", "Course Lesson"):
        assert doc_events[doctype] == {"after_insert": _CONTENT_HOOK, "on_update": _CONTENT_HOOK, "on_trash": _CONTENT_HOOK}
    assert doc_events["File"] == {"after_insert": _FILE_HOOK, "on_update": _FILE_HOOK, "on_trash": _FILE_HOOK}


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
    # Nothing is queued before the commit: the hook does no I/O.
    assert queued == []
    module.frappe.db.commit()

    assert len(queued) == 1
    job = queued[0]
    assert job["path"] == "raven_chat_bridge.lms_sync_notify.post_lms_sync_notice"
    assert job["queue"] == "short"
    assert job["deduplicate"] is True
    # Our own guarded after-commit callback, not Frappe's unguarded one.
    assert job["enqueue_after_commit"] is False
    # The notice reaches the job intact; ``enqueue`` kept none of it.
    assert set(job["kwargs"]) == {"notice"}
    assert job["enqueue_event"] is None
    notice = _notice(job)
    assert job["job_id"] == module.notice_job_id(notice)
    assert (notice["doctype"], notice["name"], notice["event"]) == (doctype, "lesson-1", event)
    if event == "delete":
        assert notice["modified"].endswith("Z")
    else:
        # 12:30 in Cairo (UTC+3 in October 2026) is 09:30 UTC.
        assert notice["modified"] == "2026-10-12T09:30:00.000000Z"


def test_a_rolled_back_save_queues_nothing(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    module.frappe.db.rollback()
    module.frappe.db.commit()
    assert queued == []


def test_the_queued_job_runs_with_the_kwargs_frappe_hands_it(monkeypatch, tmp_path) -> None:
    """Hook -> commit -> real ``enqueue`` signature -> ``method(**kwargs)`` -> one signed POST.

    The defect this pins: spreading the notice as ``**notice`` let
    ``enqueue`` keep ``event`` for itself, and every job failed with a
    ``TypeError`` before posting anything.
    """

    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    queued = _queue(module)
    sent = _capture_post(monkeypatch, module)
    lines = _audit(monkeypatch, module)

    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    module.enqueue_lms_file_notice(_doc("File", "f1a2", attached_to_doctype="Course Lesson"), "on_trash")
    module.frappe.db.commit()
    for job in queued:
        _execute(module, job)

    assert [json.loads(request["data"]) for request in sent] == [_notice(job) for job in queued]
    assert [json.loads(request["data"])["event"] for request in sent] == ["update", "delete"]
    assert sum('"outcome":"http_202"' in line for line in lines) == 2


_ENQUEUE_PARAMETERS_EXPECTED = frozenset({
    "method", "queue", "timeout", "event", "is_async", "async", "job_name", "now",
    "enqueue_after_commit", "on_success", "on_failure", "at_front", "job_id",
    "deduplicate", "at_front_when_starved",
})


def test_the_job_keyword_is_not_a_parameter_frappe_enqueue_keeps(monkeypatch, tmp_path) -> None:
    """``_ENQUEUE_PARAMETERS`` is Frappe 16's ``enqueue`` signature; the job keyword is not in it."""

    module = _module(monkeypatch, tmp_path)
    _queue(module)
    named = {
        name for name, parameter in inspect.signature(module.frappe.enqueue).parameters.items()
        if parameter.kind is not inspect.Parameter.VAR_KEYWORD
    }
    # The fake's signature and the module's list are both Frappe's.
    assert named | {"async"} == _ENQUEUE_PARAMETERS_EXPECTED
    # Every ``frappe.enqueue`` call in the module hands the job exactly one
    # keyword, the module's ``_JOB_KWARG``, and spreads nothing it cannot see.
    tree = ast.parse((_BRIDGE_SOURCE / "raven_chat_bridge/lms_sync_notify.py").read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "enqueue"
    ]
    assert len(calls) == 1
    job_keywords: set[str] = set()
    for keyword in calls[0].keywords:
        if keyword.arg is not None:
            if keyword.arg not in _ENQUEUE_PARAMETERS_EXPECTED:
                job_keywords.add(keyword.arg)
            continue
        # Current scoped notices assemble only the two reviewed job kwargs.
        assert isinstance(keyword.value, ast.Name) and keyword.value.id == "kwargs"
        enqueue_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_enqueue_notice")
        assignments = [node for node in ast.walk(enqueue_fn) if isinstance(node, ast.Assign)]
        initial = [node for node in assignments if any(isinstance(t,ast.Name) and t.id=="kwargs" for t in node.targets)]
        assert len(initial)==1 and isinstance(initial[0].value,ast.Dict)
        assert len(initial[0].value.keys)==1 and isinstance(initial[0].value.keys[0],ast.Name) and initial[0].value.keys[0].id=="_JOB_KWARG"
        updates=[target for node in assignments for target in node.targets if isinstance(target,ast.Subscript) and isinstance(target.value,ast.Name) and target.value.id=="kwargs"]
        assert len(updates)==1 and isinstance(updates[0].slice,ast.Constant) and updates[0].slice.value=="scope_stamp"
        job_keywords.update({module._JOB_KWARG,"scope_stamp"})
    assert job_keywords == {"notice","scope_stamp"}
    assert not job_keywords & _ENQUEUE_PARAMETERS_EXPECTED
    assert module._ENQUEUE_PARAMETERS == _ENQUEUE_PARAMETERS_EXPECTED
    assert module._JOB_KWARG not in module._ENQUEUE_PARAMETERS
    # Every notice field is reserved-safe only because it is nested; ``event``
    # proves why nesting is required.
    assert "event" in module._ENQUEUE_PARAMETERS


def test_a_redis_failure_at_commit_never_escapes_the_commit(monkeypatch, tmp_path) -> None:
    """The callback runs inside ``frappe.db.commit()``; it must not raise there."""

    module = _module(monkeypatch, tmp_path)
    lines = _audit(monkeypatch, module)

    def exploding(*_args, **_kwargs):
        raise ConnectionError("redis is down")

    module.frappe.enqueue = exploding
    later: list[str] = []
    module.enqueue_lms_content_notice(_doc("Course Lesson", "secret-lesson"), "on_update")
    # Another app's after-commit callback, registered after ours.
    module.frappe.db.after_commit.add(lambda: later.append("ran"))

    module.frappe.db.commit()

    assert later == ["ran"]
    assert any('"outcome":"not_queued"' in line and '"doctype":"Course Lesson"' in line for line in lines)
    assert all("secret-lesson" not in line for line in lines)


def test_the_same_change_collapses_but_a_new_change_is_never_dropped(monkeypatch, tmp_path) -> None:
    """Frappe skips a ``job_id`` that is queued *or started*.

    With one id per document, a change committed while the previous job was
    already running (and may have posted) was dropped.  The id is per change.
    """

    module = _module(monkeypatch, tmp_path)
    active: set[str] = set()
    queued = _queue(module, active=active)

    first = _doc("Course Lesson", "anatomy-lesson-7")
    module.enqueue_lms_content_notice(first, "on_update")
    module.enqueue_lms_content_notice(first, "on_update")  # the same change, reported twice
    module.frappe.db.commit()
    assert len(queued) == 1  # collapsed; the job is now "started" (still in ``active``)

    second = _doc("Course Lesson", "anatomy-lesson-7")
    second.modified = "2026-10-12 12:31:00.000000"
    module.enqueue_lms_content_notice(second, "on_update")
    module.enqueue_lms_content_notice(second, "on_trash")
    module.frappe.db.commit()

    assert [(_notice(job)["event"], _notice(job)["modified"][:19]) for job in queued] == [
        ("update", "2026-10-12T09:30:00"),
        ("update", "2026-10-12T09:31:00"),
        ("delete", queued[2]["kwargs"]["notice"]["modified"][:19]),
    ]
    assert len({job["job_id"] for job in queued}) == 3
    assert all("anatomy" not in job["job_id"] for job in queued)


def test_on_update_during_an_insert_is_skipped(monkeypatch, tmp_path) -> None:
    """Frappe runs ``on_update`` right after ``after_insert``; one notice per insert."""

    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    doc = _doc("Course Lesson", in_insert=True)
    module.enqueue_lms_content_notice(doc, "after_insert")
    module.enqueue_lms_content_notice(doc, "on_update")
    module.frappe.db.commit()

    assert [_notice(job)["event"] for job in queued] == ["insert"]


def test_only_a_file_attached_to_a_course_lesson_is_notified(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)

    module.enqueue_lms_file_notice(_doc("File", "f1a2", attached_to_doctype="Course Lesson"), "after_insert")
    module.enqueue_lms_file_notice(_doc("File", "f1a2", attached_to_doctype="Course Lesson"), "on_trash")
    for other in ("User", "Raven Message", "Course Chapter", None, ""):
        module.enqueue_lms_file_notice(_doc("File", "f9", attached_to_doctype=other), "after_insert")
    module.enqueue_lms_file_notice(_doc("File", "f9"), "after_insert")
    module.frappe.db.commit()

    assert [(_notice(job)["doctype"], _notice(job)["name"], _notice(job)["event"]) for job in queued] == [
        ("File", "f1a2", "insert"),
        ("File", "f1a2", "delete"),
    ]


def test_a_doctype_or_method_it_does_not_own_queues_nothing(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    module.enqueue_lms_content_notice(_doc("Raven Message"), "on_update")
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "validate")
    module.enqueue_lms_content_notice(_doc("Course Lesson"), None)
    module.frappe.db.commit()
    assert queued == []


@pytest.mark.parametrize(
    "conf",
    [
        {"raven_chat_bridge_enabled": False},
        {"raven_chat_bridge_enabled": "true"},  # a truthy stand-in is not an opt-in
        {"raven_chat_bridge_enabled": 0},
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
    module.frappe.db.commit()
    assert queued == []


def test_persisted_frappe_one_enables_the_configured_lms_notice(monkeypatch,tmp_path):
    module=_module(monkeypatch,tmp_path,raven_chat_bridge_enabled=1)
    queued=_queue(module)
    module.enqueue_lms_content_notice(_doc('Course Lesson'),'on_update')
    module.frappe.db.commit()
    assert len(queued)==1


@pytest.mark.parametrize("flag", ["in_install", "in_migrate", "in_patch", "in_uninstall", "in_import"])
def test_bulk_operations_queue_nothing(monkeypatch, tmp_path, flag) -> None:
    module = _module(monkeypatch, tmp_path)
    queued = _queue(module)
    setattr(module.frappe.flags, flag, True)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    module.frappe.db.commit()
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
    module.frappe.db.commit()  # the failing enqueue runs here and must not escape
    assert ['"outcome":"not_queued"' in line for line in lines] == [True]
    queued = _queue(module)
    for doc in (None, object(), _doc("Course Lesson", ""), _doc("Course Lesson", " x"), _doc("Course Lesson", "a\nb"),
                _doc("Course Lesson", "x" * 141)):
        module.enqueue_lms_content_notice(doc, "on_update")
        module.enqueue_lms_file_notice(doc, "after_insert")
    # No ``frappe.db`` to register on: the hook itself fails, quietly.
    database = module.frappe.db
    del module.frappe.db
    before = len(lines)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    assert len(lines) == before + 1 and '"outcome":"not_queued"' in lines[-1]
    module.frappe.db = database
    module.frappe.conf = None  # a broken site config
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    module.frappe.db.commit()
    assert queued == []
    assert all('"outcome":"not_queued"' in line for line in lines)
    assert all("secret-lesson" not in line for line in lines)


def test_an_unconvertible_modified_is_stamped_now_rather_than_dropped(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path, raven_chat_bridge_timezone=None)
    queued = _queue(module)
    before = datetime.now(UTC)
    module.enqueue_lms_content_notice(_doc("Course Lesson"), "on_update")
    module.frappe.db.commit()
    assert len(queued) == 1
    stamped = datetime.fromisoformat(_notice(queued[0])["modified"].replace("Z", "+00:00"))
    assert stamped >= before.replace(microsecond=0)


# --- the background job --------------------------------------------------------


class _Response:
    def __init__(self, status: int = 202) -> None:
        self.status_code = status

    def json(self):
        return {"accepted": True}


def _capture_post(monkeypatch, module, *, response=None, error: Exception | None = None) -> list[dict]:
    sent: list[dict] = []

    def post(url, *, headers, data, timeout, allow_redirects, verify):
        assert verify is True
        assert allow_redirects is False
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

    module.post_lms_sync_notice(notice=_NOTICE)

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

    module.post_lms_sync_notice(notice=_NOTICE)

    assert len(sent) == 1  # not retried
    assert any('"outcome":"unreachable"' in line for line in lines)


def test_without_a_library_keyring_nothing_is_sent(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    sent = _capture_post(monkeypatch, module)
    lines = _audit(monkeypatch, module)

    module.post_lms_sync_notice(notice=_NOTICE)

    assert sent == []
    assert any('"outcome":"unsigned"' in line for line in lines)


def test_a_disabled_bridge_or_a_bad_job_argument_sends_nothing(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module)
    for bad in ({"doctype": "User"}, {"event": "rename"}, {"name": "a\nb"}, {"modified": "2026-10-12 09:30"},
                {"doctype": "File", "event": "rename"}, {"extra": "x"}):
        module.post_lms_sync_notice(notice={**_NOTICE, **bad})
    for not_a_notice in (None, "x", [], {"doctype": "Course Lesson"}):
        module.post_lms_sync_notice(notice=not_a_notice)
    module.frappe.conf["raven_chat_bridge_enabled"] = False
    module.post_lms_sync_notice(notice=_NOTICE)
    assert sent == []


def test_the_bridge_signed_notice_is_accepted_by_the_real_api_route(monkeypatch, tmp_path) -> None:
    """The join: the bridge's purpose, claim and path are what the API demands."""

    from scr.integrations.lms_contract import LmsSyncNotice
    from scr.shared.service_auth import ServiceKey, ServicePurpose
    from test.scr.integrations import test_lms_sync_api as api

    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library-admin")
    sent = _capture_post(monkeypatch, module)
    module.post_lms_sync_notice(notice=_NOTICE)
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
    module.post_lms_sync_notice(notice=_NOTICE)
    status, _ = api._drive(api._app(requester=recorder), sent[1]["data"], sent[1]["headers"])
    assert status == 403


def test_file_update_is_a_valid_expanded_notice(monkeypatch,tmp_path):
    module=_module(monkeypatch,tmp_path)
    _keyring(tmp_path / "library.json",purpose="library-admin")
    sent=_capture_post(monkeypatch,module)
    notice={**_NOTICE,"doctype":"File","event":"update"}
    module.post_lms_sync_notice(notice=notice)
    assert len(sent)==1 and json.loads(sent[0]["data"])==notice


def test_invalid_acceptance_body_is_not_logged_as_success(monkeypatch,tmp_path):
    module=_module(monkeypatch,tmp_path)
    _keyring(tmp_path / "library.json",purpose="library-admin")
    response=types.SimpleNamespace(status_code=202,json=lambda:{"accepted":False})
    _capture_post(monkeypatch,module,response=response)
    lines=_audit(monkeypatch,module)
    module.post_lms_sync_notice(notice=_NOTICE)
    assert any('"outcome":"invalid_receipt"'in line for line in lines)
    assert not any('"outcome":"http_202"'in line for line in lines)
