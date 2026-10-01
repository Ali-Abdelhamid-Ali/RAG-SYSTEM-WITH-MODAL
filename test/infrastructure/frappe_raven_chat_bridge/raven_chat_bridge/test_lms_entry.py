"""LMS-only assistant entry tests without a Frappe site."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _lms_entry(monkeypatch: pytest.MonkeyPatch, *, user: str, config: dict[str, object], student: bool):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = dict(config)
    frappe.session = types.SimpleNamespace(user=user)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    monkeypatch.setattr(module, "has_configured_student_role", lambda candidate: student and candidate == user)
    return module


class _Response:
    mimetype = "text/html"

    def __init__(self, body: str) -> None:
        self.body = body
        self.set_calls: list[str] = []

    def get_data(self, *, as_text: bool) -> str:
        assert as_text is True
        return self.body

    def set_data(self, body: str) -> None:
        self.body = body
        self.set_calls.append(body)


def test_lms_path_normalizes_configured_prefix_and_uses_safe_default(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch, user="student@example.invalid", config={"raven_chat_bridge_enabled": True}, student=True
    )

    assert module._lms_path() == "/lms"
    module.frappe.conf["lms_path"] = "/course/lms/"
    assert module._lms_path() == "/course/lms"
    module.frappe.conf["lms_path"] = "///"
    assert module._lms_path() == "/lms"


def test_inject_lms_button_only_for_current_enabled_student_html(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch,
        user="student@example.invalid",
        config={"raven_chat_bridge_enabled": True, "lms_path": "lms"},
        student=True,
    )
    response = _Response("<html><body><main>LMS</main></body></html>")

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path="/lms/course-1"))

    assert len(response.set_calls) == 1
    assert response.body.count('id="raven-student-assistant"') == 1
    assert response.body.index("raven-student-assistant") < response.body.index("</body>")

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path="/lms/course-1"))
    assert len(response.set_calls) == 1


@pytest.mark.parametrize(
    ("path", "mimetype", "user", "enabled", "student"),
    [
        ("/raven", "text/html", "student@example.invalid", True, True),
        ("/lms", "application/json", "student@example.invalid", True, True),
        ("/lms", "text/html", "Guest", True, True),
        ("/lms", "text/html", "Administrator", True, True),
        ("/lms", "text/html", "student@example.invalid", False, True),
        ("/lms", "text/html", "student@example.invalid", True, False),
    ],
)
def test_inject_lms_button_denies_non_lms_non_html_or_ineligible_sessions(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    mimetype: str,
    user: str,
    enabled: bool,
    student: bool,
) -> None:
    module = _lms_entry(
        monkeypatch,
        user=user,
        config={"raven_chat_bridge_enabled": enabled, "lms_path": "lms"},
        student=student,
    )
    response = _Response("<html><body>LMS</body></html>")
    response.mimetype = mimetype

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path=path))

    assert response.set_calls == []
    assert "raven-student-assistant" not in response.body
