"""Static profile census only: never imports Frappe, native controllers or product."""
import ast
import json
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
SOURCE=BASE/'raven_chat_bridge'
A0='assistant-v2/a0'
FULL='assistant-full-r1/personal-native'
AUTH='assistant-full-r1/auth-native'
ADAPTERS='assistant-full-r1/native-adapters'
ADAPTER_NAMES=frozenset({'full_files.private_forget', 'full_turns.library_tree', 'full_files.private_intent', 'full_turns.prepare', 'full_turns.poll', 'full_files.private_reuse', 'full_files.private_read'})
ADAPTER_DOCTYPES=frozenset({'Assistant Full Turn', 'Assistant Full Academic Dirty', 'Assistant Full Private Resource', 'Assistant Full Decision'})
ACADEMIC='assistant-full-r1/academic-transport'
ACADEMIC_NAMES=frozenset({'full_academic_outbox.preview','full_academic_outbox.confirm','full_academic_outbox.status'})
ACADEMIC_DOCTYPES=frozenset({'Assistant Full Academic Event','Assistant Full Academic Transfer'})
SOURCES='assistant-full-r1/sources-core'
SOURCE_DOCTYPES=frozenset({'Assistant Full Source'})
AUTH_NAMES=frozenset({'full_browser.bootstrap','full_browser.renew','full_browser.logout'})
AUTH_DOCTYPES=frozenset({'Assistant Full Session','Assistant Full Auth Grant','Assistant Full Auth Event'})
A0_NAMES=frozenset({'commissioning.linkage_status','commissioning.acceptance_chain',
    'commissioning.acceptance_revocation_state','library_actions.library_tree',
    'library_actions.save_library_selection','lms_entry.open_assistant','vault.view_answer'})
FULL_NAMES=frozenset({'personal_entry.open_assistant','personal_entry.new_conversation',
    'personal_entry.list_conversations','personal_native_adapters.get_user_list',
    'personal_native_adapters.get_all_channels','personal_native_adapters.get_channels',
    'personal_native_adapters.create_direct_message_channel'})
ALIASES={
    'raven.api.raven_users.get_list':'raven_chat_bridge.personal_native_adapters.get_user_list',
    'raven.api.raven_channel.get_all_channels':'raven_chat_bridge.personal_native_adapters.get_all_channels',
    'raven.api.raven_channel.get_channels':'raven_chat_bridge.personal_native_adapters.get_channels',
    'raven.api.raven_channel.create_direct_message_channel':'raven_chat_bridge.personal_native_adapters.create_direct_message_channel'}
CORE_ALIASES=dict(ALIASES)
C3B='assistant-full-r1/personal-native-c3b'
C3B_NAMES=frozenset(['personal_file_api.download_file', 'personal_file_api.get_attached_images', 'personal_file_api.get_files_by_search_text', 'personal_file_api.get_files_in_folder', 'personal_file_api.get_preview_link', 'personal_file_api.get_previews', 'personal_file_api.move_file', 'personal_file_api.unzip_file', 'personal_file_api.zip_files', 'personal_generic.export_query', 'personal_messages.chat_stream_get_messages', 'personal_messages.chat_stream_get_newer_messages', 'personal_messages.chat_stream_get_older_messages', 'personal_messages.document_link_get_preview_data', 'personal_messages.get_pinned_messages', 'personal_messages.raven_channel_member_get_channel_members', 'personal_messages.raven_channel_member_mark_channel_as_unread', 'personal_messages.raven_message_attach_file_to_document', 'personal_messages.raven_message_download_batch_files', 'personal_messages.raven_message_fetch_recent_files', 'personal_messages.raven_message_forward_message', 'personal_messages.raven_message_get_all_files_shared_in_channel', 'personal_messages.raven_message_get_count_for_pagination_of_files', 'personal_messages.raven_message_get_message_batch', 'personal_messages.raven_message_get_message_readers', 'personal_messages.raven_message_get_messages_with_dates', 'personal_messages.raven_message_get_unread_count_for_channel', 'personal_messages.raven_message_save_message', 'personal_messages.threads_get_number_of_replies', 'personal_messages.threads_get_thread_details', 'personal_messages.upload_file_with_message', 'personal_queries.mentions_get_mentions', 'personal_queries.mentions_get_unread_mention_count', 'personal_queries.notifications_get_notifications', 'personal_queries.notifications_get_unread_notification_message_ids', 'personal_queries.raven_message_get_saved_messages', 'personal_queries.raven_message_get_timeline_message_content', 'personal_queries.raven_message_get_unread_count_for_channels', 'personal_queries.search_get_channel_files', 'personal_queries.search_get_search_result', 'personal_queries.search_search_links', 'personal_queries.threads_get_all_threads', 'personal_queries.threads_get_other_threads', 'personal_queries.threads_get_unread_threads', 'personal_realtime.check_packet', 'personal_search.search_link', 'personal_search.search_widget', 'personal_search.sqlite_search', 'personal_search.validate_link_and_fetch'])
ALIASES={'download_file': 'raven_chat_bridge.personal_file_api.download_file',
 'frappe.client.validate_link_and_fetch': 'raven_chat_bridge.personal_search.validate_link_and_fetch',
 'frappe.core.api.file.get_attached_images': 'raven_chat_bridge.personal_file_api.get_attached_images',
 'frappe.core.api.file.get_files_by_search_text': 'raven_chat_bridge.personal_file_api.get_files_by_search_text',
 'frappe.core.api.file.get_files_in_folder': 'raven_chat_bridge.personal_file_api.get_files_in_folder',
 'frappe.core.api.file.move_file': 'raven_chat_bridge.personal_file_api.move_file',
 'frappe.core.api.file.unzip_file': 'raven_chat_bridge.personal_file_api.unzip_file',
 'frappe.core.api.file.zip_files': 'raven_chat_bridge.personal_file_api.zip_files',
 'frappe.core.doctype.file.file.download_file': 'raven_chat_bridge.personal_file_api.download_file',
 'frappe.core.doctype.file.file.get_attached_images': 'raven_chat_bridge.personal_file_api.get_attached_images',
 'frappe.core.doctype.file.file.get_files_by_search_text': 'raven_chat_bridge.personal_file_api.get_files_by_search_text',
 'frappe.core.doctype.file.file.get_files_in_folder': 'raven_chat_bridge.personal_file_api.get_files_in_folder',
 'frappe.core.doctype.file.file.move_file': 'raven_chat_bridge.personal_file_api.move_file',
 'frappe.core.doctype.file.file.unzip_file': 'raven_chat_bridge.personal_file_api.unzip_file',
 'frappe.core.doctype.file.file.zip_files': 'raven_chat_bridge.personal_file_api.zip_files',
 'frappe.desk.reportview.export_query': 'raven_chat_bridge.personal_generic.export_query',
 'frappe.desk.search.search_link': 'raven_chat_bridge.personal_search.search_link',
 'frappe.desk.search.search_widget': 'raven_chat_bridge.personal_search.search_widget',
 'frappe.handler.download_file': 'raven_chat_bridge.personal_file_api.download_file',
 'frappe.utils.file_manager.download_file': 'raven_chat_bridge.personal_file_api.download_file',
 'raven.api.chat_stream.get_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_messages',
 'raven.api.chat_stream.get_newer_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_newer_messages',
 'raven.api.chat_stream.get_older_messages': 'raven_chat_bridge.personal_messages.chat_stream_get_older_messages',
 'raven.api.document_link.get_preview_data': 'raven_chat_bridge.personal_messages.document_link_get_preview_data',
 'raven.api.mentions.get_mentions': 'raven_chat_bridge.personal_queries.mentions_get_mentions',
 'raven.api.mentions.get_unread_mention_count': 'raven_chat_bridge.personal_queries.mentions_get_unread_mention_count',
 'raven.api.notifications.get_notifications': 'raven_chat_bridge.personal_queries.notifications_get_notifications',
 'raven.api.notifications.get_unread_notification_message_ids': 'raven_chat_bridge.personal_queries.notifications_get_unread_notification_message_ids',
 'raven.api.preview_links.get_preview_link': 'raven_chat_bridge.personal_file_api.get_preview_link',
 'raven.api.preview_links.get_previews': 'raven_chat_bridge.personal_file_api.get_previews',
 'raven.api.raven_channel.create_direct_message_channel': 'raven_chat_bridge.personal_native_adapters.create_direct_message_channel',
 'raven.api.raven_channel.get_all_channels': 'raven_chat_bridge.personal_native_adapters.get_all_channels',
 'raven.api.raven_channel.get_channels': 'raven_chat_bridge.personal_native_adapters.get_channels',
 'raven.api.raven_channel_member.get_channel_members': 'raven_chat_bridge.personal_messages.raven_channel_member_get_channel_members',
 'raven.api.raven_channel_member.mark_channel_as_unread': 'raven_chat_bridge.personal_messages.raven_channel_member_mark_channel_as_unread',
 'raven.api.raven_message.attach_file_to_document': 'raven_chat_bridge.personal_messages.raven_message_attach_file_to_document',
 'raven.api.raven_message.download_batch_files': 'raven_chat_bridge.personal_messages.raven_message_download_batch_files',
 'raven.api.raven_message.fetch_recent_files': 'raven_chat_bridge.personal_messages.raven_message_fetch_recent_files',
 'raven.api.raven_message.forward_message': 'raven_chat_bridge.personal_messages.raven_message_forward_message',
 'raven.api.raven_message.get_all_files_shared_in_channel': 'raven_chat_bridge.personal_messages.raven_message_get_all_files_shared_in_channel',
 'raven.api.raven_message.get_count_for_pagination_of_files': 'raven_chat_bridge.personal_messages.raven_message_get_count_for_pagination_of_files',
 'raven.api.raven_message.get_message_batch': 'raven_chat_bridge.personal_messages.raven_message_get_message_batch',
 'raven.api.raven_message.get_message_readers': 'raven_chat_bridge.personal_messages.raven_message_get_message_readers',
 'raven.api.raven_message.get_messages_with_dates': 'raven_chat_bridge.personal_messages.raven_message_get_messages_with_dates',
 'raven.api.raven_message.get_pinned_messages': 'raven_chat_bridge.personal_messages.get_pinned_messages',
 'raven.api.raven_message.get_saved_messages': 'raven_chat_bridge.personal_queries.raven_message_get_saved_messages',
 'raven.api.raven_message.get_timeline_message_content': 'raven_chat_bridge.personal_queries.raven_message_get_timeline_message_content',
 'raven.api.raven_message.get_unread_count_for_channel': 'raven_chat_bridge.personal_messages.raven_message_get_unread_count_for_channel',
 'raven.api.raven_message.get_unread_count_for_channels': 'raven_chat_bridge.personal_queries.raven_message_get_unread_count_for_channels',
 'raven.api.raven_message.save_message': 'raven_chat_bridge.personal_messages.raven_message_save_message',
 'raven.api.raven_users.get_list': 'raven_chat_bridge.personal_native_adapters.get_user_list',
 'raven.api.search.get_channel_files': 'raven_chat_bridge.personal_queries.search_get_channel_files',
 'raven.api.search.get_search_result': 'raven_chat_bridge.personal_queries.search_get_search_result',
 'raven.api.search.search_links': 'raven_chat_bridge.personal_queries.search_search_links',
 'raven.api.search.sqlite_search': 'raven_chat_bridge.personal_search.sqlite_search',
 'raven.api.threads.get_all_threads': 'raven_chat_bridge.personal_queries.threads_get_all_threads',
 'raven.api.threads.get_number_of_replies': 'raven_chat_bridge.personal_messages.threads_get_number_of_replies',
 'raven.api.threads.get_other_threads': 'raven_chat_bridge.personal_queries.threads_get_other_threads',
 'raven.api.threads.get_thread_details': 'raven_chat_bridge.personal_messages.threads_get_thread_details',
 'raven.api.threads.get_unread_threads': 'raven_chat_bridge.personal_queries.threads_get_unread_threads',
 'raven.api.upload_file.upload_file_with_message': 'raven_chat_bridge.personal_messages.upload_file_with_message'}
C3B_DOCTYPES=frozenset({'Assistant Personal File'})
A0_DOCTYPES=frozenset({'Assistant Outbox','Assistant Inbox Receipt','Assistant Policy Lock','Assistant Answer Vault','Assistant Tombstone'})
FULL_DOCTYPES=frozenset({'Assistant Personal Ownership','Assistant Personal Conversation'})


def contract():return json.loads((BASE/'endpoint_contracts.json').read_text())


def retired():
    candidates=[BASE.parent/'contracts/assistant_v2/retired_routes.json',BASE/'contracts/assistant_v2/retired_routes.json']
    return json.loads(next(path for path in candidates if path.is_file()).read_text())['exposures']


def validate_profiles(metadata=None,baseline=None):
    metadata=contract() if metadata is None else metadata
    baseline=retired() if baseline is None else baseline
    records=metadata['endpoints'];declared={row['endpoint']:row for row in records}
    assert len(declared)==len(records)==metadata['endpoint_count']==76
    assert all(row['profile'] in {A0,FULL,C3B,AUTH,ACADEMIC,ADAPTERS} and row['allow_guest'] is False for row in records)
    for profile,names in ((A0,A0_NAMES),(FULL,FULL_NAMES),(C3B,C3B_NAMES),(AUTH,AUTH_NAMES),(ACADEMIC,ACADEMIC_NAMES),(ADAPTERS,ADAPTER_NAMES)):
        assert {row['endpoint'] for row in records if row['profile']==profile}=={'raven_chat_bridge.'+name for name in names}
    kept={r['route'] for r in baseline if r['method']=='RPC' and r['status']=='kept'}
    assert kept=={'raven_chat_bridge.'+name for name in A0_NAMES}
    alias_rows=metadata['native_aliases']
    assert len(alias_rows)==61 and all(row['profile']==(FULL if row['route'] in CORE_ALIASES else C3B) for row in alias_rows)
    assert {row['route']:row['target'] for row in alias_rows}==ALIASES
    assert all(row['target'] in declared and declared[row['target']]['profile']==row['profile'] for row in alias_rows)
    # These exact native routes were removed from A0 and are separately bound
    # to new Full managed-only wrappers; the old A0 disposition stays frozen.
    for route in CORE_ALIASES:
        old=[r for r in baseline if r['method']=='RPC-ALIAS' and r['route']==route]
        assert len(old)==1 and old[0]['status']=='removed'
    assert set(metadata['doctype_profiles'])=={A0,FULL,C3B,AUTH,SOURCES,ACADEMIC,ADAPTERS}
    assert set(metadata['doctype_profiles'][A0])==A0_DOCTYPES and len(metadata['doctype_profiles'][A0])==5
    assert set(metadata['doctype_profiles'][FULL])==FULL_DOCTYPES and len(metadata['doctype_profiles'][FULL])==2
    assert set(metadata['doctype_profiles'][C3B])==C3B_DOCTYPES and len(metadata['doctype_profiles'][C3B])==1
    assert set(metadata['doctype_profiles'][AUTH])==AUTH_DOCTYPES and len(metadata['doctype_profiles'][AUTH])==3
    assert set(metadata['doctype_profiles'][ACADEMIC])==ACADEMIC_DOCTYPES
    assert set(metadata['doctype_profiles'][SOURCES])==SOURCE_DOCTYPES
    assert set(metadata['doctype_profiles'][ADAPTERS])==ADAPTER_DOCTYPES and len(ADAPTER_DOCTYPES)==4
    return declared


def declared_full_rpcs():
    validate_profiles()
    return set(FULL_NAMES|C3B_NAMES|AUTH_NAMES|ACADEMIC_NAMES|ADAPTER_NAMES)


def runtime_signatures():
    actual={}
    for path in SOURCE.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
            deco=next((d for d in node.decorator_list if isinstance(d,ast.Call) and ast.unparse(d.func)=='frappe.whitelist'),None)
            if deco is None:continue
            name='raven_chat_bridge.'+path.stem+'.'+node.name
            assert name not in actual
            options={item.arg:ast.literal_eval(item.value) for item in deco.keywords}
            actual[name]=(ast.unparse(node.args),options.get('methods',[]),options.get('allow_guest',False),ast.unparse(node.returns) if node.returns else None)
    return actual


def assert_runtime_surface(metadata=None):
    declared=validate_profiles(metadata)
    assert runtime_signatures()=={name:(row['input_signature'],row['http_methods'],row['allow_guest'],row['output_type']) for name,row in declared.items()}
    tree=ast.parse((SOURCE/'hooks.py').read_text())
    actual=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='override_whitelisted_methods' for t in n.targets))
    assert actual==ALIASES


def assert_classified(exposures,baseline=None,metadata=None):
    baseline=retired() if baseline is None else baseline
    declared=validate_profiles(metadata,baseline)
    metadata=contract() if metadata is None else metadata
    old={(r['source'],r['method'],r['route']):r for r in baseline}
    assert len(old)==len(baseline)
    full={( 'bridge/'+row['source'],'RPC',name) for name,row in declared.items() if row['profile'] in {FULL,C3B,AUTH,ACADEMIC,ADAPTERS}}
    aliases={('bridge/raven_chat_bridge/hooks.py','RPC-ALIAS',row['route']) for row in metadata['native_aliases']}
    actual=[]
    for exposure in exposures:
        key=(exposure['source'],exposure['method'],exposure['route']);actual.append(key)
        if key in full or key in aliases:continue
        assert key in old,('Unclassified surface',key)
        # Removed legacy RPCs and aliases must stay absent; only the exact
        # separately declared Full aliases above may reuse native route names.
        if exposure['method'] in {'RPC','RPC-ALIAS'}:
            assert old[key]['status']=='kept',('Resurrected legacy surface',key)
    assert len(actual)==len(set(actual))
    assert full|aliases<=set(actual)
