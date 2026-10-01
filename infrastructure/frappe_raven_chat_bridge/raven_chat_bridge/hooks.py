app_name = "raven_chat_bridge"
app_title = "Raven Chat Bridge"
app_publisher = "University"
app_description = "Dispatch one explicitly configured Raven student bot to MedMo"
app_email = ""
app_license = "MIT"

after_install = "raven_chat_bridge.provisioning.after_install"
after_migrate = "raven_chat_bridge.provisioning.after_migrate"
after_request = ["raven_chat_bridge.lms_entry.inject_lms_assistant_button"]

# The event handler returns unless all feature gates and ownership checks pass.
# It does not alter Raven globally and does not replace every Raven AI bot.
doc_events = {
    "Raven Message": {
        "after_insert": "raven_chat_bridge.events.enqueue_student_message",
        "on_update": "raven_chat_bridge.events.enqueue_edited_student_message",
    }
}

extend_doctype_class = {
    "Raven Message": ["raven_chat_bridge.overrides.BridgeRavenMessage"],
}

# Consumed by the small Raven frontend/server patch.  It filters only the
# bridge's native message actions and never changes normal human-chat actions.
raven_message_action_filters = ["raven_chat_bridge.ui_actions.filter_message_actions"]

# Revisit only bridge-marked messages that never reached durable API acceptance.
# Ordinary Raven conversations do not receive a marker and are never scanned.
scheduler_events = {
    "cron": {
        "*/5 * * * *": ["raven_chat_bridge.events.reconcile_pending_handoffs"],
    }
}
