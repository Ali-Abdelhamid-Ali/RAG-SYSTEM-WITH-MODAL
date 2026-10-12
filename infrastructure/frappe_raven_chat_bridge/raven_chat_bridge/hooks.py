app_name = "raven_chat_bridge"
app_title = "Raven Chat Bridge"
app_publisher = "University"
app_description = "Dispatch one explicitly configured Raven student bot to MedMo"
app_email = ""
app_license = "MIT"

# ``after_install`` is strict; ``after_migrate`` never raises (a provisioning
# error disables the bridge instead of failing the university's migrate);
# ``before_uninstall`` removes the app's own actions, selection fields and
# scheduled job and keeps the core student data columns (see provisioning).
after_install = "raven_chat_bridge.provisioning.after_install"
after_migrate = "raven_chat_bridge.provisioning.after_migrate"
before_uninstall = "raven_chat_bridge.provisioning.before_uninstall"
after_request = ["raven_chat_bridge.lms_entry.inject_lms_assistant_button"]

# The event handler returns unless all feature gates and ownership checks pass.
# It does not alter Raven globally and does not replace every Raven AI bot.
doc_events = {
    # The one producer of an API-confirmed identity retirement.  It is a hook
    # in this standalone app, not a change to Frappe or Raven: it reads
    # nothing, writes nothing to the university's data, and can never fail
    # their delete.  ``after_delete`` rather than ``on_trash`` so the
    # confirmation follows the commit, and the whole handler is a no-op unless
    # ``raven_chat_bridge_identity_retirement_enabled`` is explicitly true.
    #
    # ``validate`` keeps a student the bridge gave Raven's access role a
    # Website User: on Raven 3 that role has ``desk_access=1``, and Frappe
    # would otherwise promote the student to a System User on any save.  It
    # touches nothing else and never raises (decision ق-T).
    "User": {
        "validate": "raven_chat_bridge.provisioning.keep_bridge_student_website_user",
        "after_delete": "raven_chat_bridge.identity_retirement.confirm_user_retirement",
    },
    "Raven Channel": {
        "before_save": "raven_chat_bridge.library_selection.prevent_library_selection_channel_state_mutation",
    },
    "Raven Message": {
        "before_insert": "raven_chat_bridge.library_selection.reject_untrusted_library_selection_snapshot",
        "before_save": "raven_chat_bridge.library_selection.prevent_library_selection_snapshot_mutation",
        "after_insert": "raven_chat_bridge.events.enqueue_student_message",
        "on_update": "raven_chat_bridge.events.enqueue_edited_student_message",
    },
    # M13 T13: tell the API that LMS content changed.  Each handler only
    # queues a job after commit and never raises, so it cannot fail the
    # university's save or delete; it is a no-op unless the bridge is enabled
    # and the LMS sync principal is configured (``lms_sync_notify``).
    "LMS Course": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
    },
    "Course Chapter": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
    },
    "Course Lesson": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice",
    },
    # Only a ``File`` attached to a ``Course Lesson`` is notified; the handler
    # returns for every other file before doing anything else.
    "File": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_file_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_file_notice",
    },
}

extend_doctype_class = {
    "Raven Message": ["raven_chat_bridge.overrides.BridgeRavenMessage"],
}

# Consumed only by Raven patch 0001, which adds this hook.  Stock Raven never
# calls it; without the patch the bridge also installs no message actions
# (``raven_chat_bridge_patch_features`` off, decision ق-O).
raven_message_action_filters = ["raven_chat_bridge.ui_actions.filter_message_actions"]

# Revisit only bridge-marked messages that never reached durable API acceptance.
# Ordinary Raven conversations do not receive a marker and are never scanned.
# The job returns at once while ``raven_chat_bridge_enabled`` is off.
scheduler_events = {
    "cron": {
        "*/5 * * * *": ["raven_chat_bridge.events.reconcile_pending_handoffs"],
    }
}
