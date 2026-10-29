"""Bridge action-menu authorization tests without a Frappe site."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _actions(monkeypatch: pytest.MonkeyPatch, *, user: str = "student@example.invalid"):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {}
    frappe.session = types.SimpleNamespace(user=user)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    frappe.utils = types.SimpleNamespace(strip_html_tags=lambda value: value)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.ui_actions")


def _message(**overrides):
    values = {
        "name": "message-a",
        "owner": "student@example.invalid",
        "is_bot_message": False,
        "bot": None,
        "channel_id": "thread-a",
        "rag_chat_handoff_channel_id": "thread-a",
        "text": "I prefer short revision sessions.",
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


def test_filter_actions_preserves_non_bridge_actions_and_exposes_only_authorized_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _actions(monkeypatch)
    bot = types.SimpleNamespace(raven_user="bot-raven-user")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda user, channel: bot if (user, channel) == ("student@example.invalid", "thread-a") else None)
    actions = [
        {"action_name": "Raven: Forward"},
        {"action_name": module.ACTION_REMEMBER},
        types.SimpleNamespace(action_name=module.ACTION_STATUS),
        {"action_name": module.ACTION_FEEDBACK},
    ]

    question_names = [module._action_name(item) for item in module.filter_message_actions(_message(), actions)]
    reply_names = [
        module._action_name(item)
        for item in module.filter_message_actions(_message(owner="bot-owner", is_bot_message=True, bot="bot-raven-user"), actions)
    ]
    foreign_names = [
        module._action_name(item)
        for item in module.filter_message_actions(_message(rag_chat_handoff_channel_id="foreign-thread"), actions)
    ]

    assert question_names == ["Raven: Forward", module.ACTION_REMEMBER, module.ACTION_STATUS]
    assert reply_names == ["Raven: Forward", module.ACTION_FEEDBACK]
    assert foreign_names == ["Raven: Forward"]


def test_authorized_source_rejects_invalid_or_foreign_student_message_before_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _actions(monkeypatch)
    calls: list[tuple[str, str]] = []
    module.frappe.get_doc = lambda doctype, message_id: calls.append((doctype, message_id)) or _message(
        owner="other@example.invalid"
    )
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda channel: "student@example.invalid")

    with pytest.raises(ValueError, match="Raven message is invalid"):
        module._authorized_source("", require_student_message=True)
    with pytest.raises(PermissionError, match="not this student's question"):
        module._authorized_source("message-a", require_student_message=True)

    assert calls == [("Raven Message", "message-a")]


def test_memory_approval_uses_only_server_verified_student_source(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _actions(monkeypatch)
    source = _message(text="I prefer morning study.")
    forwarded: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(module, "_authorized_source", lambda source_id, *, require_student_message: (source, "thread-a"))
    monkeypatch.setattr(
        module,
        "approve_memory_fact",
        lambda channel, source_id, text, kind: forwarded.append((channel, source_id, text, kind)) or {"id": "fact-a"},
    )

    assert module.approve_memory_fact_from_action("message-a", "profile") == {"id": "fact-a"}
    assert forwarded == [("thread-a", "message-a", "I prefer morning study.", "profile")]


def test_feedback_requires_the_current_students_managed_bot_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _actions(monkeypatch)
    bot = types.SimpleNamespace(raven_user="bot-raven-user")
    forwarded: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda user, channel: bot)
    monkeypatch.setattr(
        module,
        "set_message_feedback",
        lambda channel, source_id, feedback, **kwargs: forwarded.append((channel, source_id, feedback, kwargs)) or {"updated": True},
    )

    monkeypatch.setattr(module, "_authorized_source", lambda *_args, **_kwargs: (_message(is_bot_message=False), "thread-a"))
    with pytest.raises(PermissionError, match="only available"):
        module.set_message_feedback_from_action("message-a", "like")

    monkeypatch.setattr(
        module,
        "_authorized_source",
        lambda *_args, **_kwargs: (_message(is_bot_message=True, bot="bot-raven-user"), "thread-a"),
    )
    assert module.set_message_feedback_from_action("reply-a", "like") == {"updated": True}
    assert forwarded == [("thread-a", "reply-a", "like", {"reason_code": None, "detail": None, "suggested_answer": None})]
    module.set_message_feedback_from_action('reply-a','dislike',reason_code='incorrect',detail='explanation',suggested_answer='correction')
    assert forwarded[-1][-1]=={'reason_code':'incorrect','detail':'explanation','suggested_answer':'correction'}


def test_status_action_exposes_only_mapped_safe_status_text(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _actions(monkeypatch)
    monkeypatch.setattr(module, "_authorized_source", lambda *_args, **_kwargs: (_message(), "thread-a"))
    monkeypatch.setattr(module, "handoff_status", lambda _channel, _source: {"status": "uncertain", "error": "secret upstream detail"})

    assert module.handoff_status_from_action("message-a") == {
        "message": "Delivery is uncertain. Open the assistant panel to review the next step."
    }

    monkeypatch.setattr(module, "handoff_status", lambda *_args: {"status": "unrecognized", "error": "secret upstream detail"})
    assert module.handoff_status_from_action("message-a") == {"message": "Response status is unavailable."}


def test_thread_channel_prefers_verified_handoff_marker_and_action_name_supports_menu_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _actions(monkeypatch)

    assert module._thread_channel_for_message(_message(rag_chat_handoff_channel_id="managed-thread", channel_id="other")) == "managed-thread"
    assert module._thread_channel_for_message(_message(rag_chat_handoff_channel_id="", channel_id="thread-a")) == "thread-a"
    assert module._action_name({"action_name": module.ACTION_STATUS}) == module.ACTION_STATUS
    assert module._action_name(types.SimpleNamespace(action_name=module.ACTION_STATUS)) == module.ACTION_STATUS
