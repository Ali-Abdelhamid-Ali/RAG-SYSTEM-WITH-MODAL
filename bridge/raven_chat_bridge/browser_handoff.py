"""Opt-in direct browser dispatch; never a silent server transport fallback."""
import frappe

DISPATCH_MODE = "raven_chat_bridge_dispatch_mode"
def browser_dispatch_enabled():
    value = frappe.conf.get(DISPATCH_MODE, "server")
    if value not in ("server", "browser") or type(value) is not str:
        raise frappe.ValidationError("Invalid assistant dispatch mode")
    if value == "browser" and frappe.conf.get("raven_chat_bridge_browser_auth_enabled") is not True:
        raise frappe.ValidationError("Browser dispatch requires browser authentication")
    return value == "browser"

def announce_pending(*, user, channel_id, question_id, source_revision):
    # Frappe queues publication until commit; rollback never emits metadata.
    frappe.publish_realtime("raven_assistant_handoff", {
        "channel_id": channel_id, "question_message_id": question_id,
        "source_revision": source_revision,
    }, user=user, after_commit=True)
