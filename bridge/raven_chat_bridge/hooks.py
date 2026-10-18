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
before_install = "raven_chat_bridge.provisioning.before_install"
after_install = "raven_chat_bridge.provisioning.after_install"
after_migrate = "raven_chat_bridge.provisioning.after_migrate"
before_uninstall = "raven_chat_bridge.provisioning.before_uninstall"
after_request = ["raven_chat_bridge.lms_entry.inject_lms_assistant_button", "raven_chat_bridge.browser_auth.include_raven_browser_adapter"]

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
        "before_validate": "raven_chat_bridge.managed_visibility.validate_private_assistant_channel",
        "validate": "raven_chat_bridge.managed_visibility.validate_private_assistant_channel",
        "before_save": "raven_chat_bridge.library_selection.prevent_library_selection_channel_state_mutation",
    },
    "Raven Message": {
        "before_insert": ["raven_chat_bridge.library_selection.reject_untrusted_library_selection_snapshot", "raven_chat_bridge.native_feedback.guard_fields"],
        "before_save": ["raven_chat_bridge.library_selection.prevent_library_selection_snapshot_mutation", "raven_chat_bridge.native_feedback.guard_fields"],
        "after_insert": "raven_chat_bridge.events.enqueue_student_message",
        "on_update": "raven_chat_bridge.events.enqueue_edited_student_message",
    },
    "Raven Message Reaction": {
        "before_save": "raven_chat_bridge.native_feedback.guard_reaction_update",
        "before_rename": "raven_chat_bridge.native_feedback.guard_reaction_rename",
        "after_insert": "raven_chat_bridge.native_feedback.reaction_changed",
        "after_delete": "raven_chat_bridge.native_feedback.reaction_doc_deleted",
    },
    # M13 T13: tell the API that LMS content changed.  Each handler only
    # queues a job after commit and never raises, so it cannot fail the
    # university's save or delete; it is a no-op unless the bridge is enabled
    # and the LMS sync principal is configured (``lms_sync_notify``).
    # Native reference inserts/saves/trash become parent update hints. Raw DB
    # reorder/delete still require periodic reconciliation; no LMS override.
    "Chapter Reference": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
    },
    "Lesson Reference": {
        "after_insert": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
        "on_trash": "raven_chat_bridge.lms_sync_notify.enqueue_lms_reference_notice",
    },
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
        "on_update": "raven_chat_bridge.lms_sync_notify.enqueue_lms_file_notice",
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
        "* * * * *": ["raven_chat_bridge.native_feedback.reconcile_due"],
    }
}

# Privacy stays active for existing assistant messages even with dispatch off.
override_whitelisted_methods = {
    "raven.api.raven_message.send_message_with_attachments": "raven_chat_bridge.raven_message_guard.send_message_with_attachments",
    "raven.api.raven_users.get_list": "raven_chat_bridge.managed_visibility.get_user_list",
    "raven.api.raven_channel.get_all_channels": "raven_chat_bridge.managed_visibility.get_all_channels",
    "raven.api.raven_channel.get_channels": "raven_chat_bridge.managed_visibility.get_channels",
    "raven.api.raven_channel.create_direct_message_channel": "raven_chat_bridge.managed_visibility.create_direct_message_channel",
}

# Additive veto: G2 must prove this is the first effective controller hook.
has_permission = {
    "Raven User": "raven_chat_bridge.managed_visibility.managed_document_permission",
    "Raven Bot": "raven_chat_bridge.managed_visibility.managed_document_permission",
    "Raven Channel": "raven_chat_bridge.managed_visibility.managed_document_permission",
}
permission_query_conditions = {
    "Raven User": "raven_chat_bridge.managed_visibility.user_query_conditions",
    "Raven Bot": "raven_chat_bridge.managed_visibility.bot_query_conditions",
    "Raven Channel": "raven_chat_bridge.managed_visibility.channel_query_conditions",
}

# Raven raw reaction deletion explicitly invokes this existing native hook.
raven_message_reaction_after_delete = ["raven_chat_bridge.native_feedback.reaction_deleted"]
