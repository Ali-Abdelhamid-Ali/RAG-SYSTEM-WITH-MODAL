"""Session-to-relay authorization checks without a Frappe runtime."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


class _DB:
    def __init__(self, *, enabled: int, roles: list[str]) -> None:
        self.enabled = enabled
        self.roles = roles

    def get_all(self, doctype: str, *, filters: dict, pluck: str, limit_page_length: int) -> list[str]:
        assert doctype == "Has Role"
        return list(self.roles)

    def get_value(self, doctype: str, name: str, field: str) -> int:
        assert (doctype, name, field) == ("User", "student@example.invalid", "enabled")
        return self.enabled


def _stream_adapter(
    monkeypatch: pytest.MonkeyPatch, *, user: str, enabled: int, roles: list[str]
):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_student_roles": "Student"}
    frappe.db = _DB(enabled=enabled, roles=roles)
    frappe.session = types.SimpleNamespace(user=user)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.stream_adapter")


def test_relay_registration_requires_a_current_enabled_student(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _stream_adapter(monkeypatch, user="student@example.invalid", enabled=1, roles=["Student"])

    assert adapter._session_student() == "student@example.invalid"


@pytest.mark.parametrize(
    ("user", "enabled", "roles"),
    [
        ("Guest", 1, ["Student"]),
        ("Administrator", 1, ["Student"]),
        ("student@example.invalid", 0, ["Student"]),
        ("student@example.invalid", 1, []),
    ],
)
def test_relay_registration_rejects_logged_out_disabled_or_role_revoked_session(
    monkeypatch: pytest.MonkeyPatch, user: str, enabled: int, roles: list[str]
) -> None:
    adapter = _stream_adapter(monkeypatch, user=user, enabled=enabled, roles=roles)

    with pytest.raises(PermissionError, match="authenticated Raven student session"):
        adapter._session_student()
