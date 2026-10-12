"""Focused bridge authorization tests that run without a Frappe site."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest


_MODULE_PATH = (
    Path(__file__).resolve().parents[4]
    / "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/provisioning.py"
)


class _RoleDB:
    def __init__(self, rows: list[str]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict, str, int]] = []

    def get_all(self, doctype: str, *, filters: dict, pluck: str, limit_page_length: int) -> list[str]:
        self.calls.append((doctype, filters, pluck, limit_page_length))
        return list(self.rows)


def _provisioning(monkeypatch: pytest.MonkeyPatch, *, roles: list[str], configured: object):
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_student_roles": configured}
    frappe.db = _RoleDB(roles)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    spec = importlib.util.spec_from_file_location("bridge_provisioning_for_test", _MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, frappe.db


def test_student_role_check_queries_current_rows_not_frappe_role_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _provisioning(monkeypatch, roles=["Student"], configured="Student,LMS Student")

    assert module.has_configured_student_role("student@example.invalid") is True
    assert db.calls == [
        (
            "Has Role",
            {
                "parent": "student@example.invalid",
                "parenttype": "User",
                "role": ["in", ["Student", "LMS Student"]],
            },
            "role",
            2,
        )
    ]


def test_removed_student_role_is_denied_on_the_next_bridge_check(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _provisioning(monkeypatch, roles=[], configured="Student")

    assert module.has_configured_student_role("student@example.invalid") is False
    assert db.calls


def test_missing_configured_roles_or_invalid_user_is_denied_without_a_role_query(monkeypatch: pytest.MonkeyPatch) -> None:
    module, db = _provisioning(monkeypatch, roles=["Student"], configured="")

    assert module.has_configured_student_role("student@example.invalid") is False
    assert module.has_configured_student_role("") is False
    assert db.calls == []


def test_lifecycle_provisions_the_source_revision_marker_before_message_handoffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bridge upgrade must repair all handoff fields before UI traffic.

    The source-revision marker is deliberately lifecycle-owned.  A request
    must fail closed when it is absent; bootstrap invokes ``after_migrate`` to
    install it before the Raven UI accepts another student message.
    """

    module, _ = _provisioning(monkeypatch, roles=[], configured="Student")

    class _SchemaDB:
        def __init__(self) -> None:
            self.indexes: list[tuple[str, list[str], str]] = []

        def get_value(self, *_args, **_kwargs):
            return None

        def add_index(self, doctype: str, fields: list[str], name: str) -> None:
            self.indexes.append((doctype, fields, name))

    inserted: list[dict] = []

    class _CustomField:
        def __init__(self, values: dict) -> None:
            self.values = values

        def insert(self, **_kwargs) -> None:
            inserted.append(self.values)

    schema_db = _SchemaDB()
    module.frappe.db = schema_db
    module.frappe.get_doc = lambda values: _CustomField(values)
    module.frappe.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
    module._handoff_schema_verified = False

    module.ensure_message_handoff_custom_fields()

    revision = [field for field in inserted if field["fieldname"] == module.HANDOFF_SOURCE_REVISION_FIELD]
    assert revision == [
        {
            "doctype": "Custom Field",
            "dt": "Raven Message",
            "fieldname": "rag_chat_source_revision",
            "label": "RAG Chat Source Revision",
            "fieldtype": "Int",
            "insert_after": "rag_chat_question_digest",
            "read_only": 1,
            "hidden": 1,
            "no_copy": 1,
        }
    ]
    assert schema_db.indexes == [
        ("Raven Message", [module.HANDOFF_STATE_FIELD, module.HANDOFF_NEXT_ATTEMPT_FIELD, "creation"], module._HANDOFF_INDEX)
    ]


def test_selection_state_is_additive_bridge_owned_and_provisioned_only_by_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _ = _provisioning(monkeypatch, roles=[], configured="Student")

    class _SchemaDB:
        def get_value(self, *_args, **_kwargs):
            return None

    inserted: list[dict] = []

    class _CustomField:
        def __init__(self, values: dict) -> None:
            self.values = values

        def insert(self, **_kwargs) -> None:
            inserted.append(self.values)

    module.frappe.db = _SchemaDB()
    module.frappe.get_doc = lambda values: _CustomField(values)
    module.frappe.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
    module.ensure_library_selection_custom_fields()

    assert {(field["dt"], field["fieldname"], field["fieldtype"], field["read_only"], field["hidden"], field["no_copy"]) for field in inserted} == {
        ("Raven Message", module.LIBRARY_SELECTION_MESSAGE_FIELD, "Long Text", 1, 1, 1),
        ("Raven Message", module.LIBRARY_SELECTION_TOKEN_FIELD, "Data", 1, 1, 1),
        ("Raven Channel", module.LIBRARY_SELECTION_TOKENS_FIELD, "Long Text", 1, 1, 1),
        ("Raven Channel", module.LIBRARY_BOUND_COURSE_FIELD, "Data", 1, 1, 1),
        ("Raven Channel", module.LIBRARY_CHAT_SELECTION_FIELD, "Long Text", 1, 1, 1),
    }


# --- M13 B3: patch-free install, safe migrate and uninstall, student grant ---

_SELECTION_KEYS = {
    ("Raven Message", "rag_library_selection_json"),
    ("Raven Message", "rag_library_selection_token"),
    ("Raven Channel", "rag_library_selection_tokens_json"),
    ("Raven Channel", "rag_library_chat_selection_json"),
    ("Raven Channel", "rag_library_bound_course_ref"),
}
_CORE_KEYS = {("Raven Bot", "student_user")} | {
    ("Raven Message", name)
    for name in (
        "rag_chat_handoff_state",
        "rag_chat_handoff_channel_id",
        "rag_chat_job_id",
        "rag_chat_question_digest",
        "rag_chat_source_revision",
        "rag_chat_handoff_attempts",
        "rag_chat_next_attempt_at",
    )
}


class _Site:
    """In-memory stand-in for the few Frappe records the lifecycle touches."""

    def __init__(self) -> None:
        self.custom_fields: dict[tuple[str, str], dict] = {}
        self.actions: dict[str, dict] = {}
        self.jobs: dict[str, str] = {}
        self.indexes: list[tuple[str, tuple[str, ...], str]] = []
        self.deleted: list[tuple[str, str]] = []
        self.fail_delete: set[str] = set()

    # frappe.db
    def exists(self, doctype: str, filters: dict) -> bool:
        assert doctype == "Custom Field"
        return (filters["dt"], filters["fieldname"]) in self.custom_fields

    def get_value(self, doctype: str, filters, fields, as_dict: bool = False):
        if doctype == "Custom Field":
            row = self.custom_fields.get((filters["dt"], filters["fieldname"]))
            return dict(row) if row else None
        if doctype == "Raven Message Action":
            for row in self.actions.values():
                if row["action_name"] == filters["action_name"]:
                    return dict(row)
            return None
        raise AssertionError(doctype)

    def add_index(self, doctype: str, fields: list[str], name: str) -> None:
        self.indexes.append((doctype, tuple(fields), name))

    # frappe module functions
    def get_doc(self, values: dict):
        site = self

        class _Doc:
            def insert(self, **_kwargs) -> None:
                if values["doctype"] == "Custom Field":
                    site.custom_fields[(values["dt"], values["fieldname"])] = dict(values)
                elif values["doctype"] == "Raven Message Action":
                    site.actions[f"action-{len(site.actions) + 1}"] = dict(values)
                else:
                    raise AssertionError(values["doctype"])

        return _Doc()

    def get_all(self, doctype: str, *, filters: dict, pluck: str, **_kwargs) -> list[str]:
        assert pluck == "name"
        if doctype == "Raven Message Action":
            return [
                name
                for name, row in self.actions.items()
                if all(row.get(key) == value for key, value in filters.items())
            ]
        if doctype == "Custom Field":
            key = (filters["dt"], filters["fieldname"])
            return [f"{key[0]}-{key[1]}"] if key in self.custom_fields else []
        if doctype == "Scheduled Job Type":
            return [name for name, method in self.jobs.items() if method == filters["method"]]
        raise AssertionError(doctype)

    def delete_doc(self, doctype: str, name: str, **_kwargs) -> None:
        if doctype in self.fail_delete:
            raise RuntimeError(f"cannot delete {doctype}")
        self.deleted.append((doctype, name))
        if doctype == "Raven Message Action":
            del self.actions[name]
        elif doctype == "Custom Field":
            dt, fieldname = name.split("-", 1)
            del self.custom_fields[(dt, fieldname)]
        elif doctype == "Scheduled Job Type":
            del self.jobs[name]


def _lifecycle(monkeypatch: pytest.MonkeyPatch, *, conf: dict | None = None):
    module, _ = _provisioning(monkeypatch, roles=[], configured="Student")
    site = _Site()
    frappe = module.frappe
    frappe.conf = dict(conf or {})
    frappe.db = site
    frappe.get_doc = site.get_doc
    frappe.get_all = site.get_all
    frappe.delete_doc = site.delete_doc
    frappe.ValidationError = type("ValidationError", (Exception,), {})
    frappe.PermissionError = type("PermissionError", (Exception,), {})
    frappe.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
    frappe.logged = []
    frappe.log_error = lambda **kwargs: frappe.logged.append(kwargs)
    installer = types.ModuleType("frappe.installer")
    installer.writes = []
    installer.update_site_config = lambda key, value: installer.writes.append((key, value))
    monkeypatch.setitem(sys.modules, "frappe.installer", installer)
    module._handoff_schema_verified = False
    return module, site, installer


@pytest.mark.parametrize("value", [None, False, "true", "True", 1, "1", "yes", [True]])
def test_patch_features_are_off_unless_the_switch_is_the_json_boolean_true(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    module, _, _ = _lifecycle(monkeypatch, conf={} if value is None else {"raven_chat_bridge_patch_features": value})
    assert module.patch_features_enabled() is False
    module.frappe.conf["raven_chat_bridge_patch_features"] = True
    assert module.patch_features_enabled() is True


def test_patch_free_install_creates_only_the_eight_core_fields_and_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch)

    module.after_install()

    assert set(site.custom_fields) == _CORE_KEYS
    assert site.actions == {}
    assert site.indexes == [
        ("Raven Message", ("rag_chat_handoff_state", "rag_chat_next_attempt_at", "creation"), "raven_chat_handoff_reconcile")
    ]
    assert site.custom_fields[("Raven Bot", "student_user")]["unique"] == 1


def test_patched_install_also_creates_the_selection_fields_and_the_three_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})

    module.after_install()

    assert set(site.custom_fields) == _CORE_KEYS | _SELECTION_KEYS
    assert sorted(row["custom_function_path"] for row in site.actions.values()) == [
        "raven_chat_bridge.ui_actions.approve_memory_fact_from_action",
        "raven_chat_bridge.ui_actions.handoff_status_from_action",
        "raven_chat_bridge.ui_actions.set_message_feedback_from_action",
    ]


def test_switching_patch_features_off_removes_only_the_bridge_owned_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})
    module.after_install()
    # A university action that reuses a bridge title but not its function.
    site.actions["university"] = {
        "action_name": "RAG Chat: Rate assistant reply",
        "custom_function_path": "eye_college.actions.rate",
        "action": "Custom Function",
        "enabled": 1,
    }
    module.frappe.conf["raven_chat_bridge_patch_features"] = False

    module.after_migrate()

    assert list(site.actions) == ["university"]
    # Existing selection columns may hold data; migrate does not drop them.
    assert set(site.custom_fields) == _CORE_KEYS | _SELECTION_KEYS
    assert module.frappe.conf.get("raven_chat_bridge_enabled") is None


def test_after_migrate_never_raises_and_disables_the_bridge_on_a_provisioning_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, installer = _lifecycle(monkeypatch, conf={"raven_chat_bridge_enabled": 1})
    module.after_install()
    # Someone changed one of our fields: the strict check raises ...
    site.custom_fields[("Raven Message", "rag_chat_job_id")]["fieldtype"] = "Int"
    with pytest.raises(module.frappe.ValidationError):
        module.provision_lifecycle_schema()

    # ... but the university's migrate goes on, with the feature switched off.
    module.after_migrate()

    assert installer.writes == [
        ("raven_chat_bridge_enabled", False),
        ("raven_chat_bridge_disabled_reason", "after_migrate provisioning failed: ValidationError"),
    ]
    assert module.frappe.conf["raven_chat_bridge_enabled"] is False
    assert module.frappe.logged and "bridge disabled" in module.frappe.logged[0]["title"]


def test_after_migrate_still_switches_the_running_process_off_when_the_config_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, _, installer = _lifecycle(monkeypatch, conf={"raven_chat_bridge_enabled": 1})

    def _broken() -> None:
        raise RuntimeError("database unavailable")

    def _unwritable(key, value) -> None:
        raise OSError("read-only site_config")

    def _no_error_log(**_kwargs) -> None:
        raise RuntimeError("no Error Log")

    monkeypatch.setattr(module, "ensure_student_bot_custom_field", _broken)
    installer.update_site_config = _unwritable
    module.frappe.log_error = _no_error_log

    module.after_migrate()

    assert module.frappe.conf["raven_chat_bridge_enabled"] is False
    assert module.frappe.conf["raven_chat_bridge_disabled_reason"] == "after_migrate provisioning failed: RuntimeError"


def test_after_install_stays_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    module, site, installer = _lifecycle(monkeypatch)
    site.custom_fields[("Raven Bot", "student_user")] = {"fieldtype": "Data", "options": "", "unique": 0}

    with pytest.raises(module.frappe.ValidationError):
        module.after_install()
    assert installer.writes == []


def test_before_uninstall_removes_actions_selection_fields_and_the_cron_but_keeps_core_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})
    module.after_install()
    site.jobs = {
        "events.reconcile_pending_handoffs": module.RECONCILE_JOB_METHOD,
        "other": "lms.lms.api.sync",
    }
    site.actions["university"] = {"action_name": "Translate", "custom_function_path": "eye_college.translate"}

    module.before_uninstall()

    assert set(site.custom_fields) == _CORE_KEYS
    assert list(site.actions) == ["university"]
    assert site.jobs == {"other": "lms.lms.api.sync"}
    assert not any(doctype == "Raven Bot" for doctype, _ in site.deleted)


def test_one_failing_uninstall_step_neither_blocks_the_others_nor_the_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})
    module.after_install()
    site.jobs = {"job": module.RECONCILE_JOB_METHOD}
    site.fail_delete = {"Raven Message Action"}

    module.before_uninstall()

    assert len(site.actions) == 3
    assert set(site.custom_fields) == _CORE_KEYS
    assert site.jobs == {}
    assert any("remove_bridge_message_actions" in entry["title"] for entry in module.frappe.logged)


def test_before_uninstall_documents_the_kept_core_columns_and_the_manual_removal() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")
    doc = source[source.index("def before_uninstall"):]
    assert "Kept, by decision: the eight core fields" in doc
    assert "deleting them is deleting data" in doc
    assert "trim-tables --dry-run" in doc


# --- ensure_assistant on Raven 3, where the Raven User role grants Desk ---


class _Student:
    def __init__(self, store: dict, user_type: str, roles: list[str]) -> None:
        self.store = store
        self.user_type = user_type
        self.roles = [types.SimpleNamespace(role=role) for role in roles]
        self.flags = types.SimpleNamespace()
        self.added: list[str] = []

    def get(self, field: str):
        assert field == "roles"
        return self.roles

    def add_roles(self, *roles: str) -> None:
        self.added.extend(roles)
        self.roles.extend(types.SimpleNamespace(role=role) for role in roles)
        self.store["user_type"] = self.store["after_save_user_type"]


def _grant(
    monkeypatch: pytest.MonkeyPatch, *, user_type: str, roles: list[str], after_save_user_type: str = "Website User"
):
    module, _, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_student_roles": "LMS Student,Student"})
    store = {"user_type": user_type, "after_save_user_type": after_save_user_type}
    student = _Student(store, user_type, roles)
    module.frappe.get_doc = lambda doctype, name: student

    class _DB:
        def get_value(self, doctype, filters, field=None, *args, **kwargs):
            if doctype == "User":
                assert field == "user_type"
                return store["user_type"]
            if doctype == "Raven User":
                return "raven-user-1"
            raise AssertionError(f"the grant must not read {doctype} (the role's desk_access is irrelevant)")

    module.frappe.db = _DB()
    raven_hook = types.ModuleType("raven.raven.doctype.raven_user.raven_user")
    raven_hook.calls = []
    raven_hook.add_user_to_raven = lambda doc, method: raven_hook.calls.append(doc)
    for name in ("raven", "raven.raven", "raven.raven.doctype", "raven.raven.doctype.raven_user"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "raven.raven.doctype.raven_user.raven_user", raven_hook)
    return module, student, raven_hook


@pytest.mark.parametrize("student_role", ["LMS Student", "Student"])
def test_a_plain_student_gets_raven_access_whatever_desk_access_the_raven_role_has(
    monkeypatch: pytest.MonkeyPatch, student_role: str
) -> None:
    module, student, raven_hook = _grant(monkeypatch, user_type="Website User", roles=[student_role])

    assert module._provision_current_student_raven_user("student@example.invalid") == "raven-user-1"
    assert student.added == ["Raven User"]
    assert raven_hook.calls == [student]


@pytest.mark.parametrize(
    "roles",
    [
        ["LMS Student", "System Manager"],
        ["Student", "Instructor"],
        ["LMS Student", "Moderator"],
        ["LMS Student", "Course Creator"],
        ["Student", "Academics User"],
        ["Student", "Education Manager"],
        ["LMS Student", "Raven Admin"],
    ],
)
def test_staff_holding_a_student_role_are_never_granted_raven_by_the_bridge(
    monkeypatch: pytest.MonkeyPatch, roles: list[str]
) -> None:
    module, student, raven_hook = _grant(monkeypatch, user_type="Website User", roles=roles)

    with pytest.raises(module.frappe.PermissionError, match="Staff"):
        module._provision_current_student_raven_user("student@example.invalid")
    assert student.added == [] and raven_hook.calls == []


def test_a_desk_account_is_staff_even_with_only_a_student_role(monkeypatch: pytest.MonkeyPatch) -> None:
    module, student, _ = _grant(monkeypatch, user_type="System User", roles=["LMS Student"])

    with pytest.raises(module.frappe.PermissionError, match="website account"):
        module._provision_current_student_raven_user("student@example.invalid")
    assert student.added == []


def test_an_account_without_a_configured_student_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    module, student, _ = _grant(monkeypatch, user_type="Website User", roles=["Guest", "Customer"])

    with pytest.raises(module.frappe.PermissionError, match="Only students"):
        module._provision_current_student_raven_user("student@example.invalid")
    assert student.added == []


def test_the_grant_fails_closed_if_it_would_leave_the_student_on_desk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the validate hook, Frappe would have made the student a System User."""

    module, _, raven_hook = _grant(
        monkeypatch, user_type="Website User", roles=["LMS Student"], after_save_user_type="System User"
    )

    with pytest.raises(module.frappe.ValidationError, match="Desk access"):
        module._provision_current_student_raven_user("student@example.invalid")
    assert raven_hook.calls == []


class _UserDoc:
    def __init__(self, *, user_type: str, before: str | None, roles: list[str], new: bool = False) -> None:
        self.user_type = user_type
        self._before = None if before is None else types.SimpleNamespace(user_type=before)
        self.roles = [types.SimpleNamespace(role=role) for role in roles]
        self._new = new

    def is_new(self) -> bool:
        return self._new

    def get_doc_before_save(self):
        return self._before

    def get(self, field: str):
        assert field == "roles"
        return self.roles


def _keeper(monkeypatch: pytest.MonkeyPatch, *, desk_roles: set[str]):
    module, _, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_student_roles": ["LMS Student", "Student"]})

    def _get_all(doctype, *, filters, pluck, limit_page_length):
        assert doctype == "Role" and filters["desk_access"] == 1 and pluck == "name"
        return [role for role in filters["name"][1] if role in desk_roles]

    module.frappe.get_all = _get_all
    return module


def test_the_validate_hook_keeps_a_student_given_raven_a_website_user(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _keeper(monkeypatch, desk_roles={"Raven User"})
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "Website User"


@pytest.mark.parametrize(
    ("doc_kwargs", "desk_roles"),
    [
        pytest.param(
            {"user_type": "System User", "before": "Website User", "roles": ["LMS Student", "Raven User", "Accounts User"]},
            {"Raven User", "Accounts User"},
            id="another-desk-role",
        ),
        pytest.param(
            {"user_type": "System User", "before": "Website User", "roles": ["Student", "Raven User", "Instructor"]},
            {"Raven User"},
            id="staff-role",
        ),
        pytest.param(
            {"user_type": "System User", "before": "System User", "roles": ["LMS Student", "Raven User"]},
            {"Raven User"},
            id="already-staff",
        ),
        pytest.param(
            {"user_type": "System User", "before": None, "roles": ["LMS Student", "Raven User"], "new": True},
            {"Raven User"},
            id="new-user",
        ),
        pytest.param(
            {"user_type": "System User", "before": "Website User", "roles": ["Raven User"]},
            {"Raven User"},
            id="not-a-student",
        ),
        pytest.param(
            {"user_type": "Website User", "before": "Website User", "roles": ["LMS Student", "Raven User"]},
            set(),
            id="no-promotion",
        ),
    ],
)
def test_the_validate_hook_leaves_every_other_promotion_to_frappe(
    monkeypatch: pytest.MonkeyPatch, doc_kwargs: dict, desk_roles: set[str]
) -> None:
    module = _keeper(monkeypatch, desk_roles=desk_roles)
    doc = _UserDoc(**doc_kwargs)
    expected = doc.user_type

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == expected


def test_the_validate_hook_never_fails_the_universitys_user_save(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _keeper(monkeypatch, desk_roles=set())

    def _down(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    module.frappe.get_all = _down
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "System User"
    assert module.frappe.logged
