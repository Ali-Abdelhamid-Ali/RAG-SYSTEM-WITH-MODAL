"""Reference admission precedes native quoting, pins, anchors and mutation."""
import json

import frappe

from . import personal_subjects as subjects,personal_ownership as o,personal_files as files


def preflight(values):
    channel=values.get('channel_id')
    for key in ('channel_id','parent_channel_id','in_channel','thread_id'):
        if values.get(key):subjects.require('Raven Channel',values[key])
    for key in ('message_id','base_message','from_message'):
        if values.get(key):subjects.reference('Raven Message',values[key],channel if key in {'base_message','from_message'} else None)
    identifiers=values.get('message_ids',[])
    if isinstance(identifiers,str):identifiers=json.loads(identifiers)
    if not isinstance(identifiers,list):o.deny()
    for identifier in identifiers:subjects.reference('Raven Message',identifier)
    forwarded=values.get('forwarded_message')
    if isinstance(forwarded,str):forwarded=json.loads(forwarded)
    if forwarded and forwarded.get('is_reply') and forwarded.get('linked_message'):
        # Native quoting erases linked_message later: forbid personal-origin
        # forwarding altogether before raw text is read, even to ordinary rooms.
        identifier=forwarded['linked_message']
        if subjects.managed('Raven Message',identifier):o.deny()
    if values.get('message_id') and subjects.managed('Raven Message',values['message_id']) and 'message_receivers' in values:o.deny()
    if values.get('doctype') and values.get('docname') and values['doctype'] in subjects.KINDS:
        subjects.require(values['doctype'],str(values['docname']))


def pins(doc):
    for row in getattr(doc,'pinned_messages',[]) or []:
        identifier=row.get('message_id')
        if identifier:subjects.reference('Raven Message',identifier,doc.name)


@frappe.whitelist()
def get_pinned_messages(channel_id:str):
    from raven.api.raven_message import get_pinned_messages as native
    channel=subjects.require('Raven Channel',channel_id);pins(channel)
    return native(channel_id=channel_id)


@frappe.whitelist()
def upload_file_with_message():
    from raven.api.upload_file import upload_file_with_message as native
    channel=frappe.form_dict.get('channelID')
    subjects.require('Raven Channel',channel)
    if frappe.form_dict.get('is_reply') in (1,'1',True) and frappe.form_dict.get('linked_message'):
        subjects.reference('Raven Message',frappe.form_dict['linked_message'],channel)
    with files.upload_scope(channel):return native()


@frappe.whitelist()
def raven_message_get_messages_with_dates(channel_id: str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_messages_with_dates(channel_id=channel_id)


@frappe.whitelist()
def raven_message_get_all_files_shared_in_channel(channel_id: str, file_name: str | None=None, file_type: str | None=None, start_after: int=0, page_length: int | None=None):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_all_files_shared_in_channel(channel_id=channel_id, file_name=file_name, file_type=file_type, start_after=start_after, page_length=page_length)


@frappe.whitelist()
def raven_message_get_count_for_pagination_of_files(channel_id: str, file_name: str | None=None, file_type: str | None=None):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_count_for_pagination_of_files(channel_id=channel_id, file_name=file_name, file_type=file_type)


@frappe.whitelist()
def raven_message_get_unread_count_for_channel(channel_id: str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_unread_count_for_channel(channel_id=channel_id)


@frappe.whitelist(methods=['POST'])
def raven_message_forward_message(message_receivers: list[dict], forwarded_message: dict | None=None, message_id: str | None=None):
    from raven.api import raven_message as native
    preflight(locals())
    return native.forward_message(message_receivers=message_receivers, forwarded_message=forwarded_message, message_id=message_id)


@frappe.whitelist(methods=['GET'])
def raven_message_get_message_batch(message_id: str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_message_batch(message_id=message_id)


@frappe.whitelist()
def raven_message_fetch_recent_files(channel_id: str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.fetch_recent_files(channel_id=channel_id)


@frappe.whitelist()
def raven_message_get_message_readers(message_id: str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.get_message_readers(message_id=message_id)


@frappe.whitelist()
def raven_message_save_message(message_id: str, add: str | bool=False):
    from raven.api import raven_message as native
    preflight(locals())
    return native.save_message(message_id=message_id, add=add)


@frappe.whitelist()
def raven_message_download_batch_files(message_ids: list[str] | str):
    from raven.api import raven_message as native
    preflight(locals())
    return native.download_batch_files(message_ids=message_ids)


@frappe.whitelist(methods=['POST'])
def raven_message_attach_file_to_document(message_ids: list[str], doctype: str, docname: str):
    from raven.api import raven_message as native
    preflight(locals())
    for identifier in message_ids:
        if subjects.managed('Raven Message',identifier):o.deny()
    return native.attach_file_to_document(message_ids=message_ids, doctype=doctype, docname=docname)


@frappe.whitelist(methods=['GET'])
def threads_get_number_of_replies(thread_id: str):
    from raven.api import threads as native
    preflight(locals())
    return native.get_number_of_replies(thread_id=thread_id)


@frappe.whitelist(methods=['GET'])
def threads_get_thread_details(thread_id: str):
    from raven.api import threads as native
    preflight(locals())
    return native.get_thread_details(thread_id=thread_id)


@frappe.whitelist()
def chat_stream_get_messages(channel_id: str, limit: int=20, base_message: str | None=None, update_last_visit: bool=True, anchor_to_unread: bool=False):
    from raven.api import chat_stream as native
    preflight(locals())
    return native.get_messages(channel_id=channel_id, limit=limit, base_message=base_message, update_last_visit=update_last_visit, anchor_to_unread=anchor_to_unread)


@frappe.whitelist()
def chat_stream_get_older_messages(channel_id: str, from_message: str, limit: int=20):
    from raven.api import chat_stream as native
    preflight(locals())
    return native.get_older_messages(channel_id=channel_id, from_message=from_message, limit=limit)


@frappe.whitelist()
def chat_stream_get_newer_messages(channel_id: str, from_message: str, limit: int=20, update_last_visit: bool=True):
    from raven.api import chat_stream as native
    preflight(locals())
    return native.get_newer_messages(channel_id=channel_id, from_message=from_message, limit=limit, update_last_visit=update_last_visit)


@frappe.whitelist(methods=['GET'])
def raven_channel_member_get_channel_members(channel_id: str):
    from raven.api import raven_channel_member as native
    preflight(locals())
    return native.get_channel_members(channel_id=channel_id)


@frappe.whitelist(methods=['POST'])
def raven_channel_member_mark_channel_as_unread(channel_id: str, message_id: str=None):
    from raven.api import raven_channel_member as native
    preflight(locals())
    return native.mark_channel_as_unread(channel_id=channel_id, message_id=message_id)


@frappe.whitelist(methods=['GET'])
def document_link_get_preview_data(doctype: str, docname: str | int):
    from raven.api import document_link as native
    preflight(locals())
    return native.get_preview_data(doctype=doctype, docname=docname)
