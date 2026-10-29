"""Bridge hook registration contracts for Raven message lifecycle events."""

from __future__ import annotations

import runpy
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
HOOKS = ROOT / "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/hooks.py"


def test_raven_message_edits_dispatch_only_to_the_revision_aware_bridge_handler() -> None:
    hooks = runpy.run_path(str(HOOKS))

    assert hooks["doc_events"]["Raven Channel"] == {
        "before_validate": "raven_chat_bridge.managed_visibility.validate_private_assistant_channel",
        "validate": "raven_chat_bridge.managed_visibility.validate_private_assistant_channel",
        "before_save": "raven_chat_bridge.library_selection.prevent_library_selection_channel_state_mutation",
    }
    assert hooks["doc_events"]["Raven Message"] == {
        "before_insert": ["raven_chat_bridge.library_selection.reject_untrusted_library_selection_snapshot", "raven_chat_bridge.native_feedback.guard_fields"],
        "before_save": ["raven_chat_bridge.library_selection.prevent_library_selection_snapshot_mutation", "raven_chat_bridge.native_feedback.guard_fields"],
        "after_insert": "raven_chat_bridge.events.enqueue_student_message",
        "on_update": "raven_chat_bridge.events.enqueue_edited_student_message",
    }


def test_lifecycle_hooks_cover_install_migrate_and_uninstall() -> None:
    hooks = runpy.run_path(str(HOOKS))

    assert hooks["after_install"] == "raven_chat_bridge.provisioning.after_install"
    assert hooks["after_migrate"] == "raven_chat_bridge.provisioning.after_migrate"
    assert hooks["before_uninstall"] == "raven_chat_bridge.provisioning.before_uninstall"
    assert hooks["scheduler_events"] == {
        "cron": {"*/5 * * * *": ["raven_chat_bridge.events.reconcile_pending_handoffs"], "* * * * *": ["raven_chat_bridge.native_feedback.reconcile_due"]},
    }


def test_the_user_hooks_are_the_website_user_keeper_and_the_retirement_confirmation() -> None:
    hooks = runpy.run_path(str(HOOKS))

    assert hooks["doc_events"]["User"] == {
        "validate": "raven_chat_bridge.provisioning.keep_bridge_student_website_user",
        "after_delete": "raven_chat_bridge.identity_retirement.confirm_user_retirement",
    }


def test_every_hook_target_names_a_function_the_bridge_source_defines() -> None:
    """A hook string that names a missing function fails only on a live site."""

    import ast

    hooks = runpy.run_path(str(HOOKS))
    targets: list[str] = [hooks["after_install"], hooks["after_migrate"], hooks["before_uninstall"]]
    targets += hooks["after_request"] + hooks["raven_message_action_filters"]
    for events in hooks["doc_events"].values():
        for value in events.values():
            assert isinstance(value, str) or (isinstance(value, list) and value and all(isinstance(item,str) for item in value))
            targets.extend([value] if isinstance(value,str) else value)
    for jobs in hooks["scheduler_events"]["cron"].values():
        targets += jobs
    package = HOOKS.parent
    for target in targets:
        module_path, _, name = target.rpartition(".")
        assert module_path.startswith("raven_chat_bridge."), target
        source = package / (module_path.split(".", 1)[1].replace(".", "/") + ".py")
        tree = ast.parse(source.read_text(encoding="utf-8"))
        defined = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
        assert name in defined, target
