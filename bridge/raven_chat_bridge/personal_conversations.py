"""Inactive native ordinary-thread conversations, bound to persistent ownership."""
import uuid

import frappe

from . import personal_ownership as ownership, storage


def members(channel, expected):
    rows = ownership.current_rows('Raven Channel Member',{'channel_id':channel},['user_id'],3)
    if len(rows)!=2 or {row['user_id'] for row in rows} != set(expected):
        ownership.deny()


def parent(binding, *, create=False):
    if create:
        bot = frappe.get_doc('Raven Bot',binding.bot_id,for_update=True)
        channel_id = bot.create_direct_message_channel(binding.native_owner)
    else:
        rows = ownership.current_rows('Raven Channel',{'is_direct_message':1,
            'dm_user_1':['in',[binding.student_raven_user,binding.bot_raven_user]],
            'dm_user_2':['in',[binding.student_raven_user,binding.bot_raven_user]]},['name'],2)
        if len(rows)!=1:
            ownership.deny()
        channel_id = rows[0]['name']
    doc = frappe.get_doc('Raven Channel',channel_id,for_update=True)
    if (not doc.is_direct_message or doc.is_thread or doc.type!='Private'
            or {doc.dm_user_1,doc.dm_user_2}!={binding.student_raven_user,binding.bot_raven_user}):
        ownership.deny()
    members(doc.name,[binding.student_raven_user,binding.bot_raven_user])
    return doc


def validate(record,binding):
    if (record.ownership_id!=binding.name or record.native_owner!=binding.native_owner
            or record.site!=binding.site or record.ownership_version!=binding.ownership_version
            or record.state!='active'):
        ownership.deny()
    ownership.identifier(record.name)
    if record.conversation_id!=record.name or type(record.conversation_version) is not int or record.conversation_version!=1:
        ownership.deny()
    dm=parent(binding)
    if record.parent_channel_id!=dm.name:
        ownership.deny()
    root=frappe.get_doc('Raven Message',record.root_message_id,for_update=True)
    thread=frappe.get_doc('Raven Channel',record.channel_id,for_update=True)
    if (root.owner!=binding.native_owner or root.channel_id!=dm.name or not root.is_thread
            or thread.channel_name!=root.name or not thread.is_thread or not thread.is_dm_thread
            or thread.is_direct_message or thread.type!='Private' or thread.is_ai_thread
            or getattr(thread,'thread_bot',None)):
        ownership.deny()
    members(thread.name,[binding.student_raven_user,binding.bot_raven_user])
    return record


def resolve(conversation_id, *, mutation=False):
    ownership.identifier(conversation_id)
    binding=ownership.current(lock=mutation,mutation=mutation)
    record=frappe.get_doc(ownership.CONVERSATION,conversation_id,for_update=True)
    return validate(record,binding)


def create(root_message_id):
    """Session POST+native CSRF integration only; root must already be an own message."""
    binding=ownership.current(lock=True,mutation=True)
    dm=parent(binding,create=True)
    root=frappe.get_doc('Raven Message',root_message_id,for_update=True)
    if root.owner!=binding.native_owner or root.channel_id!=dm.name or getattr(root,'is_bot_message',False):
        ownership.deny()
    existing=ownership.one(ownership.CONVERSATION,{'root_message_id':root.name},['name'])
    if existing:
        return validate(frappe.get_doc(ownership.CONVERSATION,existing['name'],for_update=True),binding)
    if root.is_thread or any(m.user not in {binding.student_raven_user,binding.bot_raven_user} for m in root.mentions):
        ownership.deny()
    from raven.api.threads import create_thread
    response=create_thread(message_id=root.name)
    if not isinstance(response,dict) or response.get('channel_id')!=dm.name or not response.get('thread_id'):
        ownership.deny()
    conversation_id=str(uuid.uuid4())
    record=storage.insert(ownership.CONVERSATION,conversation_id,site=binding.site,
        native_owner=binding.native_owner,ownership_id=binding.name,ownership_version=binding.ownership_version,
        conversation_id=conversation_id,conversation_version=1,
        parent_channel_id=dm.name,root_message_id=root.name,channel_id=response['thread_id'],state='active')
    return validate(record,binding)


def projection(conversation_id):
    record=resolve(conversation_id)
    binding=ownership.current()
    validate(record,binding)
    return {'owner':ownership.projection(binding),'conversation_id':record.conversation_id,
            'conversation_version':record.conversation_version,'root_message_id':record.root_message_id,
            'channel_id':record.channel_id,'native_kind':'ordinary-private-dm-thread',
            'is_ai_thread':False,'thread_bot':None}
