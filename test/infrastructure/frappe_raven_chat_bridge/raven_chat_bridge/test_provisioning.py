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
