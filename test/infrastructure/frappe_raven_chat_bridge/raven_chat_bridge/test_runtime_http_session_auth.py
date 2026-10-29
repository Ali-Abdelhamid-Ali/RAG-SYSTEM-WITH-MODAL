"""Opt-in live proof for Frappe login/logout enforcement in the isolated site."""

from __future__ import annotations

import json
import os
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest


_ENABLE = "RAVEN_ISOLATED_HTTP_SESSION_AUTH"
_CONTAINER = "raven-isolated-bench-1"
_RUNTIME_MODULE = "raven_chat_bridge._runtime_http_session_auth"
_HELPER = Path(__file__).with_name("runtime_http_session_auth.py")


def _enabled() -> bool:
    return os.environ.get(_ENABLE) == "1"


@pytest.mark.skipif(not _enabled(), reason="set RAVEN_ISOLATED_HTTP_SESSION_AUTH=1 for the local Bench proof")
def test_runtime_http_session_login_logout_enforcement() -> None:
    """Run only against the named synthetic Bench; the helper cleans up in finally."""
    subprocess.run(
        ["docker", "cp", str(_HELPER), f"{_CONTAINER}:/tmp/runtime_http_session_auth.py"],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    command = """set -eu
cd /home/frappe/frappe-bench
ln -sf /tmp/runtime_http_session_auth.py apps/raven_chat_bridge/raven_chat_bridge/_runtime_http_session_auth.py
trap 'rm -f apps/raven_chat_bridge/raven_chat_bridge/_runtime_http_session_auth.py /tmp/runtime_http_session_auth.py' EXIT
cd sites
../env/bin/python -m frappe.utils.bench_helper frappe --site raven.localhost execute raven_chat_bridge._runtime_http_session_auth.main
"""
    try:
        completed = subprocess.run(
            ["docker", "exec", _CONTAINER, "sh", "-lc", command],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        marker = _json_line(exc.stdout or "", "RAVEN_SESSION_AUTH_FAILURE=")
        raise AssertionError(f"isolated helper failed: {marker}") from None
    evidence = _json_line(completed.stdout, "RAVEN_SESSION_AUTH_EVIDENCE=")
    cleanup = _json_line(completed.stdout, "RAVEN_SESSION_AUTH_CLEANUP=")
    assert evidence["guest_status"] in {401, 403}
    assert evidence["login_status"] == 200
    assert evidence["provision_status"] == 200
    assert evidence["disabled_status"] in {401, 403}
    assert evidence["role_login_status"] == 200
    assert evidence["role_removed_status"] in {401, 403}
    assert evidence["restored_status"] == 200
    assert evidence["logout_status"] == 200
    assert evidence["post_logout_status"] in {401, 403}
    assert evidence["isolation_positive_status"] == 200
    assert evidence["foreign_owner_status"] == 200
    assert evidence["foreign_denied_status"] in {401, 403}
    assert evidence["pre_expiry_status"] == 200
    assert evidence["expired_status"] in {401, 403}
    assert evidence["retrieval_results_unchanged"] is True
    assert evidence["workflow_artifacts_unchanged"] is True
    assert cleanup == {"channel_memberships_remaining": 0, "exact_objects_remaining": 0, "sessions_remaining": 0}


def _json_line(output: str, prefix: str) -> dict[str, object]:
    for line in output.splitlines():
        if line.startswith(prefix):
            value = json.loads(line.removeprefix(prefix))
            assert isinstance(value, dict)
            return value
    raise AssertionError(f"missing {prefix} metadata")


_HELPER_PATH = Path(__file__).with_name("runtime_http_session_auth.py")


def _load_helper(monkeypatch: pytest.MonkeyPatch, frappe: object):
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    spec = spec_from_file_location("_runtime_http_session_auth_unit", _HELPER_PATH)
    assert spec and spec.loader
    module = module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_connect_site", lambda: None)
    return module


class _FakeDB:
    def __init__(self, records: dict[str, list[dict[str, object]]]) -> None:
        self.records = records
        self.commits = 0
        self.rollbacks = 0

    def get_all(self, doctype: str, *, filters: dict[str, object], fields: list[str], limit_page_length: int):
        rows = self.records.get(doctype, [])
        matches = [row.copy() for row in rows if all(row.get(name) == value for name, value in filters.items())]
        return matches[:limit_page_length]

    def exists(self, doctype: str, name_or_filters) -> bool:
        rows = self.records.get(doctype, [])
        if isinstance(name_or_filters, dict):
            return any(all(row.get(name) == value for name, value in name_or_filters.items()) for row in rows)
        return any(row.get("name") == name_or_filters for row in rows)

    def set_value(self, doctype: str, name: str, fieldname: str, value: object) -> None:
        for row in self.records.get(doctype, []):
            if row.get("name") == name:
                row[fieldname] = value
                return
        raise AssertionError(f"unknown {doctype} {name}")

    def delete(self, doctype: str, filters: dict[str, object]) -> None:
        self.records[doctype] = [
            row for row in self.records.get(doctype, [])
            if not all(row.get(name) == value for name, value in filters.items())
        ]

    def get_value(self, doctype: str, filters, fieldname, *, as_dict: bool = False):
        rows = self.records.get(doctype, [])
        if isinstance(filters, dict):
            matches = [row.copy() for row in rows if all(row.get(name) == value for name, value in filters.items())]
        else:
            matches = [row.copy() for row in rows if row.get("name") == filters]
        if not matches:
            return None
        row = matches[0]
        if as_dict:
            return {field: row.get(field) for field in fieldname}
        return row.get(fieldname)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def sql(self, query: str, *_args, **_kwargs):
        if "SELECT sid FROM `tabSessions`" in query:
            return []
        return [(0,)]


class _FakeFrappe:
    def __init__(self, db: _FakeDB) -> None:
        self.db = db
        self.local = SimpleNamespace(site="raven.localhost")
        self.deleted: list[tuple[str, str]] = []
        self.current_user: str | None = None
        self.cache = SimpleNamespace(hdel=lambda *_args: None, hget=lambda *_args: None)

    def set_user(self, user: str) -> None:
        self.current_user = user

    def delete_doc(self, doctype: str, name: str, **_kwargs) -> None:
        self.deleted.append((doctype, name))
        self.db.records[doctype] = [row for row in self.db.records.get(doctype, []) if row.get("name") != name]


def _owned_records(helper, user: str) -> dict[str, list[dict[str, object]]]:
    bot_name = helper._student_bot_name(user)
    student_identity = "student-raven-user"
    bot_identity = "bot-raven-user"
    first, second = sorted((student_identity, bot_identity), reverse=True)
    return {
        "User": [{"name": user}, {"name": "ali.raven.test@example.invalid"}],
        "Raven User": [
            {"name": student_identity, "user": user, "type": "User", "enabled": 1},
            {"name": bot_identity, "bot": "test-bot", "type": "Bot", "enabled": 1},
            {"name": "ali-raven-user", "user": "ali.raven.test@example.invalid", "type": "User", "enabled": 1},
        ],
        "Raven Bot": [
            {"name": "test-bot", "student_user": user, "bot_name": bot_name, "raven_user": bot_identity},
            {"name": "ali-bot", "student_user": "ali.raven.test@example.invalid", "bot_name": "ali assistant", "raven_user": "ali-bot-user"},
        ],
        "Raven Channel": [
            {"name": "test-dm", "is_direct_message": 1, "dm_user_1": first, "dm_user_2": second},
            {"name": "ali-dm", "is_direct_message": 1, "dm_user_1": "z", "dm_user_2": "a"},
        ],
        "Raven Channel Member": [],
    }


def test_cleanup_recovers_post_commit_artifacts_when_response_capture_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    placeholder = SimpleNamespace()
    helper = _load_helper(monkeypatch, placeholder)
    db = _FakeDB(_owned_records(helper, user))
    frappe = _FakeFrappe(db)
    monkeypatch.setitem(sys.modules, "frappe", frappe)

    created = helper.Created(user=user, student_raven_user="student-raven-user")
    with pytest.raises(AssertionError, match="missing bridge provisioning response"):
        helper._capture_created(created, {"message": "not-a-dict"})

    helper._cleanup(created)
    helper._assert_cleanup(created)

    assert frappe.deleted == [
        ("Raven Channel", "test-dm"),
        ("Raven Bot", "test-bot"),
        ("Raven User", "bot-raven-user"),
        ("Raven User", "student-raven-user"),
        ("User", user),
    ]
    assert all(name not in {"ali.raven.test@example.invalid", "ali-raven-user", "ali-bot", "ali-dm"} for _, name in frappe.deleted)


def test_cleanup_refuses_ambiguous_deterministic_bot_instead_of_broad_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    placeholder = SimpleNamespace()
    helper = _load_helper(monkeypatch, placeholder)
    records = _owned_records(helper, user)
    records["Raven Bot"].append(
        {"name": "duplicate-bot", "student_user": user, "bot_name": helper._student_bot_name(user), "raven_user": "duplicate-raven-user"}
    )
    db = _FakeDB(records)
    frappe = _FakeFrappe(db)
    monkeypatch.setitem(sys.modules, "frappe", frappe)

    with pytest.raises(AssertionError, match="ambiguous test-owned Raven Bot"):
        helper._cleanup(helper.Created(user=user, student_raven_user="student-raven-user"))

    assert frappe.deleted == []


def test_cleanup_assertion_keeps_captured_ids_and_detects_noop_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful-looking teardown must not hide an unperformed deletion."""

    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    helper = _load_helper(monkeypatch, SimpleNamespace())

    class NoopDeleteFrappe(_FakeFrappe):
        def delete_doc(self, doctype: str, name: str, **_kwargs) -> None:
            self.deleted.append((doctype, name))

    frappe = NoopDeleteFrappe(_FakeDB(_owned_records(helper, user)))
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    created = helper.Created(user=user, student_raven_user="student-raven-user")

    helper._cleanup(created)

    assert created.student_raven_user == "student-raven-user"
    assert created.bot is not None
    assert created.bot_raven_user is not None
    assert created.parent_channel is not None
    with pytest.raises(AssertionError, match="object remained"):
        helper._assert_cleanup(created)


def test_setup_failure_cleans_the_committed_temporary_user(monkeypatch: pytest.MonkeyPatch) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"

    class SetupDB(_FakeDB):
        def get_value(self, *_args, **_kwargs):
            return None

    db = SetupDB({"User": [{"name": user}], "Raven User": [], "Raven Bot": [], "Raven Channel": [], "Raven Channel Member": []})
    frappe = _FakeFrappe(db)

    class UserDoc:
        def insert(self, **_kwargs):
            return self

    def get_doc(payload):
        assert payload["doctype"] == "User"
        return UserDoc()

    frappe.get_doc = get_doc
    placeholder = SimpleNamespace()
    helper = _load_helper(monkeypatch, placeholder)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setattr(helper.secrets, "token_hex", lambda _length: "a" * 24)
    monkeypatch.setattr(helper.secrets, "token_urlsafe", lambda _length: "password-not-emitted")
    monkeypatch.setattr(helper, "_retrieval_result_count", lambda: 0)
    monkeypatch.setattr(helper, "_configured_eligibility_role", lambda: "Student")

    password_module = ModuleType("frappe.utils.password")
    password_module.update_password = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("password failure"))
    utils_module = ModuleType("frappe.utils")
    monkeypatch.setitem(sys.modules, "frappe.utils", utils_module)
    monkeypatch.setitem(sys.modules, "frappe.utils.password", password_module)

    with pytest.raises(RuntimeError, match="password failure"):
        helper._setup()

    assert frappe.deleted == [("User", user)]
    # The cleanup commits its independently retryable fixture/session,
    # parent, bot-identity, and user-identity stages after setup failure.
    assert db.commits == 4


def test_cleanup_rejects_foreign_response_channel_when_no_marker_bound_bot_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    placeholder = SimpleNamespace()
    helper = _load_helper(monkeypatch, placeholder)
    records = _owned_records(helper, user)
    records["Raven Bot"] = []
    db = _FakeDB(records)
    frappe = _FakeFrappe(db)
    monkeypatch.setitem(sys.modules, "frappe", frappe)

    created = helper.Created(
        user=user,
        student_raven_user="student-raven-user",
        parent_channel="ali-dm",
    )
    with pytest.raises(AssertionError, match="captured provisioning artifact is not marker-bound"):
        helper._cleanup(created)

    assert frappe.deleted == []


def test_temporary_eligibility_mutations_are_marker_scoped_and_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    role = "Student"
    placeholder = SimpleNamespace()
    helper = _load_helper(monkeypatch, placeholder)
    db = _FakeDB(
        {
            "User": [{"name": user, "enabled": 1}],
            "Has Role": [
                {"parent": user, "parenttype": "User", "parentfield": "roles", "role": role},
            ],
        }
    )
    frappe = _FakeFrappe(db)

    class HasRoleDoc:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        def insert(self, **_kwargs) -> "HasRoleDoc":
            db.records.setdefault("Has Role", []).append(self.payload.copy())
            return self

    frappe.get_doc = lambda payload: HasRoleDoc(payload)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    created = helper.Created(user=user, eligibility_role=role)

    helper._set_temporary_user_enabled(created, False)
    helper._remove_temporary_eligibility_role(created)
    assert db.records["User"][0]["enabled"] == 0
    assert db.records["Has Role"] == []

    helper._set_temporary_user_enabled(created, True)
    helper._restore_temporary_eligibility_role(created)
    assert db.records["User"][0]["enabled"] == 1
    assert db.records["Has Role"] == [
        {"doctype": "Has Role", "parent": user, "parenttype": "User", "parentfield": "roles", "role": role}
    ]


def test_temporary_eligibility_mutations_refuse_non_marker_user(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_helper(monkeypatch, SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe", _FakeFrappe(_FakeDB({"User": []})))

    with pytest.raises(AssertionError, match="non-test user"):
        helper._set_temporary_user_enabled(helper.Created(user="ali@example.invalid", eligibility_role="Student"), False)


def test_foreign_fixture_cleanup_refuses_non_deterministic_names_before_database_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    helper = _load_helper(monkeypatch, SimpleNamespace())
    db = _FakeDB({"Raven Channel": [], "Raven Message": []})
    frappe = _FakeFrappe(db)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    created = helper.Created(
        user=user,
        student_raven_user="student-raven-user",
        bot="test-bot",
        bot_raven_user="bot-raven-user",
        parent_channel="test-dm",
        fixture_root_message="untrusted-root",
        fixture_thread="untrusted-thread",
    )

    with pytest.raises(AssertionError, match="not deterministic"):
        helper._cleanup_foreign_channel_fixture(created)

    assert db.commits == 0


def test_expire_temporary_session_commits_marker_bound_expiry_before_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = "session-auth-aaaaaaaaaaaaaaaaaaaaaaaa@example.invalid"
    sid = "temporary-sid"
    helper = _load_helper(monkeypatch, SimpleNamespace())
    calls: list[tuple[str, object]] = []

    class ExpiryDB:
        def sql(self, query: str, values=None, *, as_dict: bool = False):
            if query.startswith("SELECT sid, user"):
                return [{"sid": sid, "user": user}]
            if query.startswith("SELECT sid FROM `tabSessions`"):
                return []
            if query.startswith("UPDATE `tabSessions`"):
                assert values == ("expired-threshold", sid, user)
                calls.append(("update", values))
                return []
            raise AssertionError(query)

        def commit(self) -> None:
            calls.append(("commit", None))

    class Cache:
        def hdel(self, namespace: str, cache_key: str) -> None:
            calls.append(("hdel", (namespace, cache_key)))

        def hget(self, _namespace: str, _cache_key: str):
            return None

    frappe = SimpleNamespace(db=ExpiryDB(), cache=Cache())
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    sessions = ModuleType("frappe.sessions")
    sessions.get_expired_threshold = lambda: "threshold"
    utils = ModuleType("frappe.utils")
    utils.add_to_date = lambda *_args, **_kwargs: "expired-threshold"
    monkeypatch.setitem(sys.modules, "frappe.sessions", sessions)
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)

    created = helper.Created(user=user)
    helper._expire_temporary_session(created, sid)
    helper._assert_expired_session_deleted(created, sid)

    assert calls == [
        ("update", ("expired-threshold", sid, user)),
        ("commit", None),
        ("hdel", ("session", sid)),
    ]


def test_marker_write_retries_only_transient_deadlocks_with_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_helper(monkeypatch, SimpleNamespace())
    calls: list[str] = []

    class DB:
        def commit(self) -> None:
            calls.append("commit")

        def rollback(self) -> None:
            calls.append("rollback")

    monkeypatch.setitem(sys.modules, "frappe", SimpleNamespace(db=DB()))
    monkeypatch.setattr(helper.time, "sleep", lambda delay: calls.append(f"sleep:{delay}"))
    deadlock = type("QueryDeadlockError", (Exception,), {})
    attempts = 0

    def operation() -> None:
        nonlocal attempts
        attempts += 1
        calls.append(f"operation:{attempts}")
        if attempts < 3:
            raise deadlock()

    helper._retry_marker_write(operation)

    assert calls == [
        "operation:1",
        "rollback",
        "sleep:0.05",
        "operation:2",
        "rollback",
        "sleep:0.1",
        "operation:3",
        "commit",
    ]


def test_marker_write_does_not_retry_non_deadlock_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_helper(monkeypatch, SimpleNamespace())
    calls: list[str] = []

    class DB:
        def commit(self) -> None:
            calls.append("commit")

        def rollback(self) -> None:
            calls.append("rollback")

    monkeypatch.setitem(sys.modules, "frappe", SimpleNamespace(db=DB()))

    with pytest.raises(RuntimeError, match="unexpected"):
        helper._retry_marker_write(lambda: (_ for _ in ()).throw(RuntimeError("unexpected")))

    assert calls == ["rollback"]


def test_marker_write_rolls_back_after_its_final_deadlock_before_propagating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = _load_helper(monkeypatch, SimpleNamespace())
    calls: list[str] = []

    class DB:
        def commit(self) -> None:
            calls.append("commit")

        def rollback(self) -> None:
            calls.append("rollback")

    monkeypatch.setitem(sys.modules, "frappe", SimpleNamespace(db=DB()))
    monkeypatch.setattr(helper.time, "sleep", lambda _delay: None)
    deadlock = type("QueryDeadlockError", (Exception,), {})

    with pytest.raises(deadlock):
        helper._retry_marker_write(lambda: (_ for _ in ()).throw(deadlock()))

    assert calls == ["rollback", "rollback", "rollback"]
