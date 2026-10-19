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

# Exact C3B native guards; master remains opt-in and dispatch stays closed.
override_whitelisted_methods={'download_file': 'raven_chat_bridge.personal_file_api.download_file', 'frappe.client.validate_link_and_fetch': 'raven_chat_bridge.personal_search.validate_link_and_fetch', 'frappe.core.api.file.get_attached_images': 'raven_chat_bridge.personal_file_api.get_attached_images', 'frappe.core.api.file.get_files_by_search_text': 'raven_chat_bridge.personal_file_api.get_files_by_search_text', 'frappe.core.api.file.get_files_in_folder': 'raven_chat_bridge.personal_file_api.get_files_in_folder', 'frappe.core.api.file.move_file': 'raven_chat_bridge.personal_file_api.move_file', 'frappe.core.api.file.unzip_file': 'raven_chat_bridge.personal_file_api.unzip_file', 'frappe.core.api.file.zip_files': 'raven_chat_bridge.personal_file_api.zip_files', 'frappe.core.doctype.file.file.download_file': 'raven_chat_bridge.personal_file_api.download_file', 'frappe.core.doctype.file.file.get_attached_images': 'raven_chat_bridge.personal_file_api.get_attached_images', 'frappe.core.doctype.file.file.get_files_by_search_text': 'raven_chat_bridge.personal_file_api.get_files_by_search_text', 'frappe.core.doctype.file.file.get_files_in_folder': 'raven_chat_bridge.personal_file_api.get_files_in_folder', 'frappe.core.doctype.file.file.move_file': 'raven_chat_bridge.personal_file_api.move_file', 'frappe.core.doctype.file.file.unzip_file': 'raven_chat_bridge.personal_file_api.unzip_file', 'frappe.core.doctype.file.file.zip_files': 'raven_chat_bridge.personal_file_api.zip_files', 'frappe.desk.reportview.export_query': 'raven_chat_bridge.personal_generic.export_query', 'frappe.desk.search.search_link': 'raven_chat_bridge.personal_search.search_link', 'frappe.desk.search.search_widget': 'raven_chat_bridge.personal_search.search_widget', 'frappe.handler.download_file': 'raven_chat_bridge.personal_file_api.download_file', 'frappe.utils.file_manager.download_file': 'raven_chat_bridge.personal_file_api.download_file', 'raven.api.chat_stream.get_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_messages', 'raven.api.chat_stream.get_newer_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_newer_messages', 'raven.api.chat_stream.get_older_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_older_messages', 'raven.api.document_link.get_preview_data': 'raven_chat_bridge.personal_messages.document_link_get_preview_data', 'raven.api.mentions.get_mentions': 'raven_chat_bridge.personal_queries.mentions_get_mentions', 'raven.api.mentions.get_unread_mention_count': 'raven_chat_bridge.personal_queries.mentions_get_unread_mention_count', 'raven.api.notifications.get_notifications': 'raven_chat_bridge.personal_queries.notifications_get_notifications', 'raven.api.notifications.get_unread_notification_message_ids': 'raven_chat_bridge.personal_queries.notifications_get_unread_notification_message_ids', 'raven.api.preview_links.get_preview_link': 'raven_chat_bridge.personal_file_api.get_preview_link', 'raven.api.preview_links.get_previews': 'raven_chat_bridge.personal_file_api.get_previews', 'raven.api.raven_channel.create_direct_message_channel': 'raven_chat_bridge.personal_native_adapters.create_direct_message_channel', 'raven.api.raven_channel.get_all_channels': 'raven_chat_bridge.personal_native_adapters.get_all_channels', 'raven.api.raven_channel.get_channels': 'raven_chat_bridge.personal_native_adapters.get_channels', 'raven.api.raven_channel_member.get_channel_members': 'raven_chat_bridge.personal_messages.raven_channel_member_get_channel_members', 'raven.api.raven_channel_member.mark_channel_as_unread': 'raven_chat_bridge.personal_messages.raven_channel_member_mark_channel_as_unread', 'raven.api.raven_message.attach_file_to_document': 'raven_chat_bridge.personal_messages.raven_message_attach_file_to_document', 'raven.api.raven_message.download_batch_files': 'raven_chat_bridge.personal_messages.raven_message_download_batch_files', 'raven.api.raven_message.fetch_recent_files': 'raven_chat_bridge.personal_messages.raven_message_fetch_recent_files', 'raven.api.raven_message.forward_message': 'raven_chat_bridge.personal_messages.raven_message_forward_message', 'raven.api.raven_message.get_all_files_shared_in_channel': 'raven_chat_bridge.personal_messages.raven_message_get_all_files_shared_in_channel', 'raven.api.raven_message.get_count_for_pagination_of_files': 'raven_chat_bridge.personal_messages.raven_message_get_count_for_pagination_of_files', 'raven.api.raven_message.get_message_batch': 'raven_chat_bridge.personal_messages.raven_message_get_message_batch', 'raven.api.raven_message.get_message_readers': 'raven_chat_bridge.personal_messages.raven_message_get_message_readers', 'raven.api.raven_message.get_messages_with_dates': 'raven_chat_bridge.personal_messages.raven_message_get_messages_with_dates', 'raven.api.raven_message.get_pinned_messages': 'raven_chat_bridge.personal_messages.get_pinned_messages', 'raven.api.raven_message.get_saved_messages': 'raven_chat_bridge.personal_queries.raven_message_get_saved_messages', 'raven.api.raven_message.get_timeline_message_content': 'raven_chat_bridge.personal_queries.raven_message_get_timeline_message_content', 'raven.api.raven_message.get_unread_count_for_channel': 'raven_chat_bridge.personal_messages.raven_message_get_unread_count_for_channel', 'raven.api.raven_message.get_unread_count_for_channels': 'raven_chat_bridge.personal_queries.raven_message_get_unread_count_for_channels', 'raven.api.raven_message.save_message': 'raven_chat_bridge.personal_messages.raven_message_save_message', 'raven.api.raven_users.get_list': 'raven_chat_bridge.personal_native_adapters.get_user_list', 'raven.api.search.get_channel_files': 'raven_chat_bridge.personal_queries.search_get_channel_files', 'raven.api.search.get_search_result': 'raven_chat_bridge.personal_queries.search_get_search_result', 'raven.api.search.search_links': 'raven_chat_bridge.personal_queries.search_search_links', 'raven.api.search.sqlite_search': 'raven_chat_bridge.personal_search.sqlite_search', 'raven.api.threads.get_all_threads': 'raven_chat_bridge.personal_queries.threads_get_all_threads', 'raven.api.threads.get_number_of_replies': 'raven_chat_bridge.personal_messages.threads_get_number_of_replies', 'raven.api.threads.get_other_threads': 'raven_chat_bridge.personal_queries.threads_get_other_threads', 'raven.api.threads.get_thread_details': 'raven_chat_bridge.personal_messages.threads_get_thread_details', 'raven.api.threads.get_unread_threads': 'raven_chat_bridge.personal_queries.threads_get_unread_threads', 'raven.api.upload_file.upload_file_with_message': 'raven_chat_bridge.personal_messages.upload_file_with_message'}
extend_doctype_class={'Raven User': ['raven_chat_bridge.personal_lifecycle.PersonalRavenUserMixin'], 'Raven Bot': ['raven_chat_bridge.personal_realtime.PersonalBotMixin'], 'Raven Channel': ['raven_chat_bridge.personal_realtime.PersonalChannelMixin'], 'Raven Channel Member': ['raven_chat_bridge.personal_realtime.PersonalMemberMixin'], 'Raven Message': ['raven_chat_bridge.personal_realtime.PersonalMessageMixin'], 'File': ['raven_chat_bridge.personal_files.PersonalFileMixin'], 'Raven Mention': ['raven_chat_bridge.personal_realtime.PersonalMentionMixin'], 'Raven Message Reaction': ['raven_chat_bridge.personal_realtime.PersonalReactionMixin'], 'Raven Pinned Messages': ['raven_chat_bridge.personal_realtime.PersonalPinMixin'], 'Raven Message Links': ['raven_chat_bridge.personal_realtime.PersonalLinkMixin']}
auth_hooks=['raven_chat_bridge.personal_generic.auth_fence']
after_request=['raven_chat_bridge.ui_bootstrap.after_request','raven_chat_bridge.personal_generic.after_request']
doc_events['DocShare']={event:'raven_chat_bridge.personal_generic.docshare_guard' for event in ('before_insert','before_validate','before_save')}
doc_events['*']={event:'raven_chat_bridge.personal_files.reference_guard' for event in ('before_insert','before_validate','before_save','before_update_after_submit')}
permission_query_conditions.update({'File':'raven_chat_bridge.personal_native_adapters.file_query','Raven Mention':'raven_chat_bridge.personal_native_adapters.mention_query','Raven Message Reaction':'raven_chat_bridge.personal_native_adapters.reaction_query','Raven Pinned Messages':'raven_chat_bridge.personal_native_adapters.pin_query','Raven Message Links':'raven_chat_bridge.personal_native_adapters.link_query','Assistant Personal File':'raven_chat_bridge.doctype_guard.query_conditions'})
has_permission['Assistant Personal File']='raven_chat_bridge.doctype_guard.permission'

# C4a source ledger uses the same closed generic native read/list guards.
has_permission['Assistant Full Source'] = 'raven_chat_bridge.doctype_guard.permission'
permission_query_conditions['Assistant Full Source'] = 'raven_chat_bridge.doctype_guard.query_conditions'

# Full academic transport is separately opt-in; no new LMS writer interception.
for _doctype in ('Assistant Full Academic Event','Assistant Full Academic Transfer'):
    has_permission[_doctype]='raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype]='raven_chat_bridge.doctype_guard.query_conditions'
scheduler_events['cron']['* * * * *'].append('raven_chat_bridge.full_academic_outbox.tick')


# Native adapters own metadata only. Generic REST/list/Admin never exposes it.
for _doctype in ('Assistant Full Turn','Assistant Full Decision','Assistant Full Private Resource','Assistant Full Academic Dirty'):
    has_permission[_doctype]='raven_chat_bridge.doctype_guard.permission'
    permission_query_conditions[_doctype]='raven_chat_bridge.doctype_guard.query_conditions'
scheduler_events['cron']['* * * * *'].append('raven_chat_bridge.full_academic_sync.tick')
