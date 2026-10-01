"""Bridge hook registration contracts for Raven message lifecycle events."""

from __future__ import annotations

import runpy
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
HOOKS = ROOT / "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/hooks.py"


def test_raven_message_edits_dispatch_only_to_the_revision_aware_bridge_handler() -> None:
    hooks = runpy.run_path(str(HOOKS))

    assert hooks["doc_events"]["Raven Message"] == {
        "after_insert": "raven_chat_bridge.events.enqueue_student_message",
        "on_update": "raven_chat_bridge.events.enqueue_edited_student_message",
    }
