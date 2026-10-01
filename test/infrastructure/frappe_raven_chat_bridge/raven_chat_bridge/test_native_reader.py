"""Native-reader provenance payload coverage without a Frappe site."""

from __future__ import annotations

from datetime import UTC, datetime
import importlib
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _reader(monkeypatch: pytest.MonkeyPatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    events = types.ModuleType("raven_chat_bridge.events")
    events._authorized_thread_bot = lambda *_args: None
    events._require_callback_request = lambda **_kwargs: None
    events._text = lambda value: getattr(value, "text", "")
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    auth = types.ModuleType("raven_chat_bridge.service_auth")
    auth.service_purpose = lambda value: value
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.service_auth", auth)
    return importlib.import_module("raven_chat_bridge.native_reader")


def test_native_reader_payload_preserves_verified_source_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    reader = _reader(monkeypatch)
    now = datetime(2026, 9, 30, tzinfo=UTC)
    source = types.SimpleNamespace(channel_id="thread", rag_chat_source_revision=3, name="source", creation=now, text="سؤال")
    channel = types.SimpleNamespace(name="thread", creation=now, last_message_timestamp=now)
    bot = types.SimpleNamespace(name="student-bot")

    payload = reader._payload(source=source, owner_user_id="student@example.invalid", bot=bot, channel=channel)

    assert payload["source_revision"] == 3
    assert payload["conversation_channel_id"] == "thread"
