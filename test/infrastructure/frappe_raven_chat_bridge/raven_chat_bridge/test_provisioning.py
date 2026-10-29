"""Focused bridge authorization tests that run without a Frappe site."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import click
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
    package_name = "legacy_bridge_provisioning_subject"
    # Relative modules hold their own frappe reference; isolate every fixture.
    for name in tuple(sys.modules):
        if name == package_name or name.startswith(package_name + '.'):
            monkeypatch.delitem(sys.modules,name,raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_student_roles": configured}
    frappe.db = _RoleDB(roles)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    package = types.ModuleType(package_name)
    package.__path__ = [str(_MODULE_PATH.parent)]
    monkeypatch.setitem(sys.modules, package_name, package)
    spec = importlib.util.spec_from_file_location(package_name + ".provisioning", _MODULE_PATH)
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
            "options": "",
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
_FEEDBACK_KEYS = {('Raven Message',field) for field in ('rag_feedback_desired','rag_feedback_revision','rag_feedback_ack_revision','rag_feedback_attempts','rag_feedback_next_attempt_at','rag_feedback_failure_code','rag_feedback_reason_code','rag_feedback_detail','rag_feedback_suggested_answer')}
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
        self.native_feedback_exists = False
        # Uninstall access revocation: user -> {"user_type", "roles", "raven_enabled"}.
        self.users: dict[str, dict] = {}
        self.bot_owners: list[str | None] = []
        self.role_deletes: list[dict] = []
        self.raven_user_updates: list[tuple[dict, str, object, bool]] = []
        self.cleared: list[str] = []

    # frappe.db
    def has_column(self,doctype,fieldname):
        return (doctype,fieldname) in self.custom_fields

    def get_column_index(self,doctype,fieldname,*,unique=False):
        return {'Key_name':'student_user'} if unique and self.custom_fields.get(('Raven Bot',fieldname),{}).get('unique') else None

    def exists(self, doctype: str, filters: dict) -> bool:
        if doctype == "Raven Message":
            assert filters == {"rag_feedback_revision":[">",0]}
            return self.native_feedback_exists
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
        if doctype == "User":
            assert fields == "user_type"
            return self.users.get(filters, {}).get("user_type")
        raise AssertionError(doctype)

    def delete(self, doctype: str, filters: dict) -> None:
        assert doctype == "Has Role" and filters["parenttype"] == "User"
        self.role_deletes.append(dict(filters))
        user = self.users[filters["parent"]]
        user["roles"] = [role for role in user["roles"] if role != filters["role"]]

    def set_value(self, doctype: str, filters: dict, field: str, value: object, update_modified: bool = True) -> None:
        assert doctype == "Raven User"
        self.raven_user_updates.append((dict(filters), field, value, update_modified))
        self.users[filters["user"]]["raven_enabled"] = value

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
        if doctype == "Raven Bot":
            assert pluck == "student_user" and filters == {"student_user": ["is", "set"]}
            return [owner for owner in self.bot_owners if owner]
        if doctype == "Has Role":
            assert pluck == "role" and filters["parenttype"] == "User" and filters["role"][0] == "in"
            return [role for role in self.users[filters["parent"]]["roles"] if role in filters["role"][1]]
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
    frappe.get_meta = lambda doctype: types.SimpleNamespace(has_field=lambda field: (doctype,field) in site.custom_fields)
    frappe.get_doc = site.get_doc
    frappe.get_all = site.get_all
    frappe.delete_doc = site.delete_doc
    frappe.clear_cache = lambda user=None: site.cleared.append(user)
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
    # These tests exercise lifecycle schema/cleanup against an in-memory DB.
    # Native compatibility has an independent real-signature/schema test suite.
    compatibility=__import__(module.__package__+'.lms_compatibility',fromlist=['assert_native_compatibility'])
    monkeypatch.setattr(compatibility,'assert_native_compatibility',lambda **kw:None)
    return module, site, installer


def _real_uninstall(module) -> None:
    with click.Context(click.Command("uninstall-app")) as context:
        context.params["dry_run"] = False
        module.before_uninstall()


@pytest.mark.parametrize("value", [None, "true", "false", [], {}])
def test_student_policy_rejects_every_present_non_boolean_without_echo(monkeypatch, value) -> None:
    module, _, _ = _lifecycle(monkeypatch)
    module.frappe.conf[module.REQUIRE_STUDENT_RECORD_CONFIG] = value
    with pytest.raises(module.frappe.ValidationError, match="^Bridge boolean configuration is invalid$"):
        module.student_record_required()


def test_student_policy_defaults_on_and_accepts_persisted_frappe_boolean_integers(monkeypatch) -> None:
    module, _, _ = _lifecycle(monkeypatch)
    assert module.student_record_required() is True
    module.frappe.conf[module.REQUIRE_STUDENT_RECORD_CONFIG] = True
    assert module.student_record_required() is True
    module.frappe.conf[module.REQUIRE_STUDENT_RECORD_CONFIG] = False
    assert module.student_record_required() is False
    module.frappe.conf[module.REQUIRE_STUDENT_RECORD_CONFIG] = 0
    assert module.student_record_required() is False
    module.frappe.conf[module.REQUIRE_STUDENT_RECORD_CONFIG] = 1
    assert module.student_record_required() is True


@pytest.mark.parametrize("has_student", [False, True])
def test_assistant_provisioning_requires_a_student_record_before_any_creation(monkeypatch, has_student) -> None:
    module, _, _ = _lifecycle(monkeypatch)
    owner = "student@example.invalid"
    module.frappe.session = types.SimpleNamespace(user=owner)
    monkeypatch.setattr(module, "has_configured_student_role", lambda user: user == owner)
    module.frappe.get_all=lambda *a,**kw:[]
    module.frappe.db = types.SimpleNamespace(
        get_value=lambda doctype, user, field: {('User',owner,'enabled'):1,('User',owner,'user_type'):'Website User'}[(doctype,user,field)],
        get_all=lambda *a,**kw:[],
        exists=lambda doctype, filters: has_student if (doctype, filters) == ("Student", {"user": owner}) else pytest.fail("unexpected read"),
    )
    if has_student:
        assert module._authenticated_student_user() == owner
    else:
        with pytest.raises(module.frappe.PermissionError, match="Education Student record"):
            module.ensure_assistant()


@pytest.mark.parametrize("command, params", [("uninstall-app", {"dry_run": True}), ("uninstall-app", {}), ("uninstall-app", {"dry_run": 0}), ("uninstall-app", {"dry_run": "false"}), ("migrate", {"dry_run": False})])
def test_uninstall_without_exact_real_command_proof_has_zero_database_activity(monkeypatch, command, params) -> None:
    module, _, _ = _lifecycle(monkeypatch)

    class NoAccess:
        def __getattr__(self, name):
            pytest.fail("an unproven uninstall must not access Frappe")

    module.frappe = NoAccess()
    with click.Context(click.Command(command)) as context:
        context.params.update(params)
        module.before_uninstall()


def test_uninstall_without_click_context_has_zero_database_activity(monkeypatch) -> None:
    module, _, _ = _lifecycle(monkeypatch)
    module.frappe = None
    module.before_uninstall()


@pytest.mark.parametrize("opt_in", [None, False, 0, 1, "true", "false"])
def test_real_uninstall_keeps_student_roles_without_json_true_opt_in(monkeypatch, opt_in) -> None:
    module, site, _ = _lifecycle(monkeypatch)
    module.frappe.conf[module.UNINSTALL_REVOKE_ACCESS_CONFIG] = opt_in
    monkeypatch.setattr(module, "revoke_bridge_student_raven_access", lambda: pytest.fail("revocation not opted in"))
    _real_uninstall(module)
    assert site.role_deletes == [] and site.raven_user_updates == []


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

    assert set(site.custom_fields) == _CORE_KEYS | _FEEDBACK_KEYS
    assert site.actions == {}
    assert site.indexes == [
        ("Raven Message", ("rag_chat_handoff_state", "rag_chat_next_attempt_at", "creation"), "raven_chat_handoff_reconcile"),
        ("Raven Message", ("is_bot_message", "rag_feedback_next_attempt_at", "name"), "rag_native_feedback_due"),
    ]
    assert site.custom_fields[("Raven Bot", "student_user")]["unique"] == 1


def test_patched_install_also_creates_the_selection_fields_and_the_three_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})

    module.after_install()

    assert set(site.custom_fields) == _CORE_KEYS | _SELECTION_KEYS | _FEEDBACK_KEYS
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
    assert set(site.custom_fields) == _CORE_KEYS | _SELECTION_KEYS | _FEEDBACK_KEYS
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

    _real_uninstall(module)

    assert set(site.custom_fields) == _CORE_KEYS | _FEEDBACK_KEYS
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

    _real_uninstall(module)

    assert len(site.actions) == 3
    assert set(site.custom_fields) == _CORE_KEYS | _FEEDBACK_KEYS
    assert site.jobs == {}
    assert any("remove_bridge_message_actions" in entry["title"] for entry in module.frappe.logged)


def test_before_uninstall_revokes_the_raven_role_the_bridge_gave_its_plain_students(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the validate hook, Raven's Desk role would promote them on their next save."""

    module, site, _ = _lifecycle(monkeypatch)
    site.users = {
        "student@example.invalid": {"user_type": "Website User", "roles": ["LMS Student", "Raven User"]},
        "graduate@example.invalid": {"user_type": "Website User", "roles": ["Raven User"]},
        "instructor@example.invalid": {"user_type": "System User", "roles": ["LMS Student", "Raven User", "Instructor"]},
        "moderator@example.invalid": {"user_type": "Website User", "roles": ["Student", "Raven User", "Moderator"]},
        "colleague@example.invalid": {"user_type": "Website User", "roles": ["Student", "Raven User"]},
    }
    module.frappe.conf[module.UNINSTALL_REVOKE_ACCESS_CONFIG] = True
    site.bot_owners = [
        "student@example.invalid",
        "graduate@example.invalid",
        "instructor@example.invalid",
        "moderator@example.invalid",
        "student@example.invalid",
        None,
    ]

    _real_uninstall(module)

    revoked = ["student@example.invalid", "graduate@example.invalid"]
    assert site.role_deletes == [
        {"parent": user, "parenttype": "User", "role": "Raven User"} for user in revoked
    ]
    assert site.raven_user_updates == [
        ({"user": user, "type": "User"}, "enabled", 0, False) for user in revoked
    ]
    assert site.cleared == revoked
    assert site.users["student@example.invalid"]["roles"] == ["LMS Student"]
    # Staff, and a student the bridge never gave a bot, keep what the university gave.
    assert "Raven User" in site.users["instructor@example.invalid"]["roles"]
    assert "Raven User" in site.users["moderator@example.invalid"]["roles"]
    assert "Raven User" in site.users["colleague@example.invalid"]["roles"]
    # Revoking a permission deletes no record.
    assert site.deleted == []


def test_the_uninstall_revocation_never_saves_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``User.save`` would run ``set_system_user``: the very promotion being prevented."""

    source = _MODULE_PATH.read_text(encoding="utf-8")
    body = source[source.index("def revoke_bridge_student_raven_access"):source.index("def before_uninstall")]
    assert 'frappe.db.delete("Has Role"' in body
    assert "get_doc(" not in body and ".save(" not in body and "remove_roles" not in body


def test_a_failing_revocation_neither_blocks_the_other_steps_nor_the_uninstall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, site, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_patch_features": True})
    module.after_install()
    site.jobs = {"job": module.RECONCILE_JOB_METHOD}
    module.frappe.conf[module.UNINSTALL_REVOKE_ACCESS_CONFIG] = True
    site.bot_owners = ["unknown@example.invalid"]
    site.users = {"unknown@example.invalid": {"user_type": "Website User", "roles": ["Raven User"]}}

    def _down(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    site.delete = _down

    _real_uninstall(module)

    assert site.actions == {} and site.jobs == {}
    assert any("revoke_bridge_student_raven_access" in entry["title"] for entry in module.frappe.logged)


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
        self.flags_at_grant = dict(vars(self.flags))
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
    assert student.flags_at_grant == {"ignore_permissions": True, "raven_chat_bridge_grant": True}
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
    def __init__(
        self,
        *,
        user_type: str,
        before: str | None,
        roles: list[str],
        new: bool = False,
        name: str = "student@example.invalid",
        bridge_grant: bool = False,
    ) -> None:
        self.name = name
        self.flags = types.SimpleNamespace()
        if bridge_grant:
            self.flags.raven_chat_bridge_grant = True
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


def _keeper(monkeypatch: pytest.MonkeyPatch, *, desk_roles: set[str], bot_owners: set[str] | None = None):
    module, _, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_student_roles": ["LMS Student", "Student"]})
    owners = {"student@example.invalid"} if bot_owners is None else bot_owners

    def _get_all(doctype, *, filters, pluck, limit_page_length):
        assert doctype == "Role" and filters["desk_access"] == 1 and pluck == "name"
        return [role for role in filters["name"][1] if role in desk_roles]

    class _DB:
        def exists(self, doctype, filters):
            assert doctype == "Raven Bot" and set(filters) == {"student_user"}
            return filters["student_user"] in owners

    module.frappe.get_all = _get_all
    module.frappe.db = _DB()
    return module


def test_the_validate_hook_keeps_a_student_given_raven_a_website_user(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _keeper(monkeypatch, desk_roles={"Raven User"})
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "Website User"


def test_the_validate_hook_recognises_the_bridge_grant_before_its_bot_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _keeper(monkeypatch, desk_roles={"Raven User"}, bot_owners=set())
    doc = _UserDoc(
        user_type="System User", before="Website User", roles=["LMS Student", "Raven User"], bridge_grant=True
    )

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "Website User"


def test_a_bridge_student_who_loses_the_student_role_stays_a_website_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ownership decides, not the current role: a graduate's next save must not open Desk."""

    module = _keeper(monkeypatch, desk_roles={"Raven User"})
    doc = _UserDoc(user_type="System User", before="Website User", roles=["Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "Website User"


def test_a_raven_role_the_university_gave_is_left_to_frappe(monkeypatch: pytest.MonkeyPatch) -> None:
    """No bridge bot and no bridge grant on this save: not ours to change."""

    module = _keeper(monkeypatch, desk_roles={"Raven User"}, bot_owners=set())
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "System User"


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
            {"user_type": "System User", "before": "Website User", "roles": ["LMS Student", "Raven User"], "name": "other@example.invalid"},
            {"Raven User"},
            id="not-a-bridge-student",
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


@pytest.mark.parametrize("failing", ["get_all", "exists"])
def test_a_failed_desk_lookup_fails_closed_without_failing_the_universitys_save(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    module = _keeper(monkeypatch, desk_roles=set())

    def _down(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    if failing == "get_all":
        module.frappe.get_all = _down
    else:
        module.frappe.db.exists = _down
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "Website User"
    assert [entry["title"] for entry in module.frappe.logged] == [
        "raven_chat_bridge: Desk check failed during a User save; kept the account a Website User"
    ]


def test_a_failed_lookup_never_touches_an_account_the_bridge_could_not_have_promoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _keeper(monkeypatch, desk_roles=set())

    def _down(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    module.frappe.get_all = _down
    module.frappe.db.exists = _down
    doc = _UserDoc(user_type="System User", before="Website User", roles=["LMS Student", "Raven User", "Instructor"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "System User"
    assert module.frappe.logged == []


def test_the_validate_hook_never_fails_the_universitys_user_save(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _keeper(monkeypatch, desk_roles=set())

    class _Broken(_UserDoc):
        def get_doc_before_save(self):
            raise RuntimeError("no snapshot")

    doc = _Broken(user_type="System User", before="Website User", roles=["LMS Student", "Raven User"])

    module.keep_bridge_student_website_user(doc, "validate")

    assert doc.user_type == "System User"
    assert module.frappe.logged


# --- ensure_assistant refuses staff that already hold a Raven identity ---


def _existing_identity(monkeypatch: pytest.MonkeyPatch, *, user_type: str, roles: list[str]):
    module, _, _ = _lifecycle(monkeypatch, conf={"raven_chat_bridge_student_roles": "LMS Student,Student"})
    reads: list[str] = []

    class _DB:
        def get_value(self, doctype, filters, fields=None, *args, **kwargs):
            reads.append(doctype)
            if doctype == "User":
                assert fields == "user_type"
                return user_type
            if doctype == "Raven User":
                return {"name": "raven-user-1", "type": "User", "enabled": 1}
            raise AssertionError(doctype)

    def _get_all(doctype, *, filters, pluck, limit_page_length):
        assert doctype == "Has Role" and pluck == "role" and filters["parenttype"] == "User"
        return [role for role in roles if role in filters["role"][1]][:limit_page_length]

    module.frappe.db = _DB()
    module.frappe.get_all = _get_all
    return module, reads


@pytest.mark.parametrize(
    ("user_type", "roles"),
    [
        pytest.param("System User", ["LMS Student", "Raven User"], id="auto-added-system-user"),
        pytest.param("System User", ["LMS Student", "Raven User", "Instructor"], id="instructor"),
        pytest.param("Website User", ["Student", "Raven User", "Moderator"], id="website-moderator"),
    ],
)
def test_staff_with_an_existing_raven_identity_get_no_student_bot(
    monkeypatch: pytest.MonkeyPatch, user_type: str, roles: list[str]
) -> None:
    module, reads = _existing_identity(monkeypatch, user_type=user_type, roles=roles)

    with pytest.raises(module.frappe.PermissionError):
        module._current_student_raven_user("someone@example.invalid")
    # Refused before the existing Raven identity could short-circuit the check.
    assert "Raven User" not in reads


def test_a_plain_student_with_an_existing_raven_identity_is_served(monkeypatch: pytest.MonkeyPatch) -> None:
    module, _ = _existing_identity(monkeypatch, user_type="Website User", roles=["LMS Student", "Raven User"])

    assert module._current_student_raven_user("student@example.invalid") == "raven-user-1"


def test_nonempty_native_feedback_refuses_uninstall_before_cleanup(monkeypatch):
    module,site,_=_lifecycle(monkeypatch)
    module.after_install()
    site.native_feedback_exists=True
    before=(dict(site.custom_fields),dict(site.actions),list(site.deleted))
    with pytest.raises(module.frappe.ValidationError,match='native feedback state requires reviewed archive'):
        _real_uninstall(module)
    assert (site.custom_fields,site.actions,site.deleted)==before
