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
after_request = ['raven_chat_bridge.ui_bootstrap.after_request']

doc_events = {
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
        'before_insert': 'raven_chat_bridge.raven_message_guard.validate_message',
        'before_save': 'raven_chat_bridge.raven_message_guard.validate_message',
        'after_insert': 'raven_chat_bridge.events.enqueue_student_message',
        'on_update': 'raven_chat_bridge.events.enqueue_edited_student_message',
    },
}
# Mutations take the stable exclusive site policy lock BEFORE native writes.
# Raw-SQL native paths must be audited before assistant_policy_lock_coverage=1.
for _doctype in ('User', 'Has Role', 'Role', 'LMS Enrollment', 'LMS Course Progress', 'Student',
                 'LMS Course', 'Course Chapter', 'Course Lesson', 'Chapter Reference', 'Lesson Reference',
                 'File', 'Raven Channel', 'Raven Channel Member'):
    _events = doc_events.setdefault(_doctype, {})
    for _event in ('before_save', 'on_trash'):
        _prior = _events.get(_event)
        _events[_event] = ([_prior] if _prior else []) + ['raven_chat_bridge.policy.mutation']
for _doctype in ('LMS Course', 'Course Chapter', 'Course Lesson', 'Chapter Reference', 'Lesson Reference', 'File'):
    _events = doc_events.setdefault(_doctype, {})
    for _event in ('after_insert', 'on_update', 'on_trash'):
        _prior = _events.get(_event)
        _prior = _prior if isinstance(_prior, list) else ([_prior] if _prior else [])
        _events[_event] = _prior + ['raven_chat_bridge.lms_sync_notify.enqueue_lms_content_notice']

scheduler_events = {'cron': {'* * * * *': ['raven_chat_bridge.control.tick']}}
has_permission = {'Raven Channel': 'raven_chat_bridge.raven_message_guard.channel_permission'}
permission_query_conditions = {}
for _doctype in ('Assistant Outbox', 'Assistant Inbox Receipt', 'Assistant Policy Lock', 'Assistant Answer Vault', 'Assistant Tombstone'):
    has_permission[_doctype] = 'raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype] = 'raven_chat_bridge.doctype_guard.query_conditions'

# Personal native surfaces are installed fail-closed; creation/UI is opt-in.
extend_doctype_class={'Raven User':['raven_chat_bridge.personal_lifecycle.PersonalRavenUserMixin']}
override_whitelisted_methods={
    'raven.api.raven_users.get_list':'raven_chat_bridge.personal_native_adapters.get_user_list',
    'raven.api.raven_channel.get_all_channels':'raven_chat_bridge.personal_native_adapters.get_all_channels',
    'raven.api.raven_channel.get_channels':'raven_chat_bridge.personal_native_adapters.get_channels',
    'raven.api.raven_channel.create_direct_message_channel':'raven_chat_bridge.personal_native_adapters.create_direct_message_channel',
}
for _doctype in ('Raven Bot','Raven User','Raven Channel','Raven Channel Member','Raven Message'):
    _native=has_permission.get(_doctype)
    has_permission[_doctype]=([_native] if _native else [])+['raven_chat_bridge.personal_native_adapters.permission']
    _events=doc_events.setdefault(_doctype,{})
    for _event in ('before_validate','before_insert','before_save','on_trash'):
        _prior=_events.get(_event)
        _prior=_prior if isinstance(_prior,list) else ([_prior] if _prior else [])
        _events[_event]=['raven_chat_bridge.personal_native_adapters.doc_event']+_prior
for _doctype,_handler in {'Raven Bot':'bot_query','Raven User':'user_query','Raven Channel':'channel_query',
        'Raven Message':'message_query','Raven Channel Member':'member_query'}.items():
    permission_query_conditions[_doctype]='raven_chat_bridge.personal_native_adapters.'+_handler
for _doctype in ('Assistant Personal Ownership','Assistant Personal Conversation'):
    has_permission[_doctype]='raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype]='raven_chat_bridge.doctype_guard.query_conditions'

# Full auth-only native session observers; no generic credential/helper interception.
on_session_creation = ['raven_chat_bridge.full_sessions.on_session_creation']
on_logout = ['raven_chat_bridge.full_sessions.on_logout']
for _event in ('on_update', 'on_trash'):
    _prior = doc_events.setdefault('User', {}).get(_event, [])
    _prior = _prior if isinstance(_prior, list) else ([_prior] if _prior else [])
    doc_events['User'][_event] = _prior + ['raven_chat_bridge.full_sessions.revoke_user']
for _doctype in ('Assistant Full Session', 'Assistant Full Auth Grant', 'Assistant Full Auth Event'):
    has_permission[_doctype] = 'raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype] = 'raven_chat_bridge.doctype_guard.query_conditions'
scheduler_events['cron']['* * * * *'].append('raven_chat_bridge.full_control.tick')
