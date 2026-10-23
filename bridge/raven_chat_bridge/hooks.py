app_name = 'raven_chat_bridge'
app_title = 'Raven Chat Bridge'
app_publisher = 'University'
app_description = 'University assistant A0 native UI, outbound pumps and encrypted Answer Vault'
app_email = ''
app_license = 'MIT'

before_install = 'raven_chat_bridge.provisioning.before_install'
after_install = 'raven_chat_bridge.provisioning.after_install'
after_migrate = 'raven_chat_bridge.provisioning.after_migrate'
before_uninstall = 'raven_chat_bridge.provisioning.before_uninstall'
# Native batch-retry ACL guard; no inbound S2S/auth middleware.
before_request = ['raven_chat_bridge.raven_message_guard.before_request']
web_include_js = ['/assets/raven_chat_bridge/js/assistant.js']

doc_events = {
    'Assistant Outbox': {'after_insert': 'raven_chat_bridge.events.control_created'},
    'User': {'validate': 'raven_chat_bridge.provisioning.keep_bridge_student_website_user'},
    'Raven Channel': {
        'validate': 'raven_chat_bridge.raven_message_guard.validate_private_assistant_channel',
    },
    'Raven Channel Member': {
        'before_save': 'raven_chat_bridge.raven_message_guard.member_guard',
        'on_trash': 'raven_chat_bridge.raven_message_guard.member_guard',
    },
    'Raven Bot': {'before_save': 'raven_chat_bridge.raven_message_guard.validate_bot'},
    'Raven Message': {
        'before_insert': ['raven_chat_bridge.raven_message_guard.validate_message',
                          'raven_chat_bridge.ui_actions.validate_creation_metadata'],
        'before_save': ['raven_chat_bridge.raven_message_guard.validate_message',
                        'raven_chat_bridge.ui_actions.validate_creation_metadata'],
        'after_insert': 'raven_chat_bridge.events.enqueue_student_message',
        'on_update': 'raven_chat_bridge.events.enqueue_edited_student_message',
    },
}
# Mutations take the stable exclusive site policy lock BEFORE native writes.
# Raw-SQL native paths must be audited before assistant_policy_lock_coverage=1.
for _doctype in ('User', 'Has Role', 'Role', 'LMS Enrollment', 'LMS Course Progress', 'Student',
                 'LMS Course', 'Course', 'Course Chapter', 'Course Lesson', 'Chapter Reference', 'Lesson Reference',
                 'File', 'Raven Channel', 'Raven Channel Member'):
    _events = doc_events.setdefault(_doctype, {})
    for _event in ('before_save', 'on_trash'):
        _prior = _events.get(_event)
        _events[_event] = ([_prior] if _prior else []) + ['raven_chat_bridge.policy.mutation']
for _doctype in ('LMS Course', 'Course', 'Course Chapter', 'Course Lesson', 'Chapter Reference', 'Lesson Reference', 'File'):
    _events = doc_events.setdefault(_doctype, {})
    for _event in ('after_insert', 'on_update', 'on_trash'):
        _prior = _events.get(_event)
        _prior = _prior if isinstance(_prior, list) else ([_prior] if _prior else [])
        _events[_event] = _prior + ['raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice']

# Acceptance cleanup is bound atomically at native creation, before indexing.
# These hooks only write signed IDs/times and a consumed marker, never network.
for _doctype in ('File', 'LMS Enrollment'):
    for _event, _handler in (('after_insert', 'cleanup_created'), ('on_trash', 'cleanup_deleting')):
        _prior = doc_events[_doctype].get(_event, [])
        _prior = _prior if isinstance(_prior, list) else [_prior]
        doc_events[_doctype][_event] = _prior + ['raven_chat_bridge.commissioning.' + _handler]

scheduler_events = {'cron': {'* * * * *': ['raven_chat_bridge.control.tick']}}
has_permission = {'Raven Channel': 'raven_chat_bridge.raven_message_guard.channel_permission',
                  'Raven Message': 'raven_chat_bridge.ui_actions.message_permission'}
permission_query_conditions = {}
for _doctype in ('Assistant Outbox', 'Assistant Inbox Receipt', 'Assistant Policy Lock', 'Assistant Answer Vault', 'Assistant Tombstone'):
    has_permission[_doctype] = 'raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype] = 'raven_chat_bridge.doctype_guard.query_conditions'
