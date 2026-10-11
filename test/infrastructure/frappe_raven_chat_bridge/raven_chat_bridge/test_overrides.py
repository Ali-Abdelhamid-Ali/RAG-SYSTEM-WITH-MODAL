"""Native thread handoff regression coverage for the Raven message override."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _overrides(monkeypatch: pytest.MonkeyPatch, handoffs: list[dict]):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge.") or name == "raven" or name.startswith("raven."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")

    class _Thread:
        def __init__(self, values: dict) -> None:
            self.name = "native-thread"
            for key, value in values.items():
                setattr(self, key, value)

        def insert(self):
            return self

    frappe.get_doc = lambda values: _Thread(values)
    monkeypatch.setitem(sys.modules, "frappe", frappe)

    events = types.ModuleType("raven_chat_bridge.events")
    events._authorized_thread_bot = lambda *_args: None
    events._feature_enabled = lambda: True
    # The parent DM is already bound to the student's managed bot.  It is not
    # an AI thread yet, so the override creates the thread and handoff below.
    events._managed_bot_for_channel = lambda *_args: types.SimpleNamespace(name="student-bot")
    events._text = lambda *_args: "trusted question"
    events.capture_library_selection_for_source = lambda *_args: None
    events.initial_dm_bot = lambda *_args: types.SimpleNamespace(name="student-bot")
    events.enqueue_verified_handoff = lambda **kwargs: handoffs.append(kwargs)
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)

    raven = types.ModuleType("raven")
    ai = types.ModuleType("raven.ai")
    ai_ai = types.ModuleType("raven.ai.ai")
    ai_ai.publish_ai_thread_created_event = lambda *_args: None
    monkeypatch.setitem(sys.modules, "raven", raven)
    monkeypatch.setitem(sys.modules, "raven.ai", ai)
    monkeypatch.setitem(sys.modules, "raven.ai.ai", ai_ai)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.overrides")


def test_initial_direct_message_handoff_uses_first_source_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    handoffs: list[dict] = []
    overrides = _overrides(monkeypatch, handoffs)
    message = types.SimpleNamespace(
        owner="student@example.invalid",
        channel_id="parent-dm",
        name="root-message",
        is_thread=0,
        save=lambda: None,
    )

    assert overrides.BridgeRavenMessage.handle_ai_message(message) is None

    assert message.is_thread == 1
    assert handoffs == [
        {
            "channel_id": "native-thread",
            "user": "student@example.invalid",
            "question_id": "root-message",
            "question": "trusted question",
            "source": message,
            "source_revision": 1,
        }
    ]
