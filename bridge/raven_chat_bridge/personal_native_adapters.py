"""Exact native metadata adapters. No arbitrary RPC proxy or broad role grant."""
import frappe

from . import config,personal_visibility as v,personal_ownership as o,personal_factories,personal_lifecycle

NATIVE_OVERRIDES={
 'raven.api.raven_users.get_list':'raven_chat_bridge.personal_native_adapters.get_user_list',
 'raven.api.raven_channel.get_all_channels':'raven_chat_bridge.personal_native_adapters.get_all_channels',
 'raven.api.raven_channel.get_channels':'raven_chat_bridge.personal_native_adapters.get_channels',
 'raven.api.raven_channel.create_direct_message_channel':'raven_chat_bridge.personal_native_adapters.create_direct_message_channel'}


def ready():
    exists=getattr(frappe.db,'table_exists',None)
    return bool(callable(exists) and exists(o.OWNERSHIP) and exists(o.CONVERSATION))


def _admit(doc,operation):
    return personal_lifecycle.admit_document(doc,operation) or personal_factories.admit(doc,operation)


def managed(doc):
    return ready() and bool(v.graph(doc)[0])


def personal_message(doc):
    if not ready():return False
    return bool(v.graph(doc)[0])


def doc_event(doc,method=None):
    """Native event's positional method is forwarded by keyword, never as ptype."""
    if not ready():return
    if _admit(doc,method or 'validate'):return
    if getattr(doc,'doctype',None)=='Raven Message' and managed(doc):
        if getattr(doc,'is_bot_message',False) or getattr(doc,'owner',frappe.session.user)!=frappe.session.user:
            o.deny()
    if getattr(doc,'doctype',None)=='Raven Channel Member':
        v.guard_member(doc,method=method)
    else:
        v.guard_document(doc,method=method)


def permission(doc,ptype=None,user=None,**kwargs):
    if not ready():return True
    if _admit(doc,ptype or 'read'):return True
    v.guard_document(doc,ptype=ptype,user=user,**kwargs)
    return True  # Continue native role/controller checks; this is not a grant.


def _channels(native_rows):
    if not isinstance(native_rows,list) or len(native_rows)>10000:o.deny()
    result=[]
    for row in native_rows:
        if not isinstance(row,dict) or not isinstance(row.get('name'),str):o.deny()
        doc=frappe.get_doc('Raven Channel',row['name'],for_update=True)
        try:v.guard_document(doc)
        except frappe.PermissionError:continue
        result.append(dict(row))
    return result


@frappe.whitelist()
def get_user_list():
    from raven.api.raven_users import get_list
    result=get_list()
    return v.filter_users(result) if ready() else result


@frappe.whitelist()
def get_all_channels(hide_archived:bool|str=True):
    from raven.api.raven_channel import get_all_channels as native
    result=native(hide_archived=hide_archived)
    if not ready():return result
    if not isinstance(result,dict) or not {'channels','dm_channels'}<=result.keys():o.deny()
    return {**result,'channels':_channels(result['channels']),'dm_channels':_channels(result['dm_channels'])}


@frappe.whitelist()
def get_channels(hide_archived:bool|str=False):
    from raven.api.raven_channel import get_channels as native
    result=native(hide_archived=hide_archived)
    return _channels(result) if ready() else result


@frappe.whitelist(methods=['POST'])
def create_direct_message_channel(user_id:str):
    from raven.api.raven_channel import create_direct_message_channel as native
    if ready():v.guard_dm_target(user_id)
    return native(user_id=user_id)


def _query(doctype,user=None):
    """Additional managed-only conditions; native conditions remain composed."""
    if not ready():return ''
    actor=user or frappe.session.user
    quoted=frappe.db.escape(actor)
    # A noneligible caller keeps ordinary University rows, never personal ones.
    try:o.session_owner();eligible=config.personal_enabled() and actor==frappe.session.user
    except frappe.PermissionError:eligible=False
    denied=("p.native_owner <> "+quoted+" OR p.state <> 'active'") if eligible else '1=1'
    condition={
      'Raven Bot':'p.bot_id = `tabRaven Bot`.name',
      'Raven User':'p.bot_raven_user = `tabRaven User`.name',
      'Raven Channel':'p.parent_channel_id = `tabRaven Channel`.name OR EXISTS (SELECT 1 FROM `tabAssistant Personal Conversation` c WHERE c.ownership_id=p.name AND c.channel_id=`tabRaven Channel`.name)',
      'Raven Message':'p.parent_channel_id = `tabRaven Message`.channel_id OR EXISTS (SELECT 1 FROM `tabAssistant Personal Conversation` c WHERE c.ownership_id=p.name AND (c.channel_id=`tabRaven Message`.channel_id OR c.root_message_id=`tabRaven Message`.name))',
      'Raven Channel Member':'p.parent_channel_id = `tabRaven Channel Member`.channel_id OR p.bot_raven_user=`tabRaven Channel Member`.user_id OR EXISTS (SELECT 1 FROM `tabAssistant Personal Conversation` c WHERE c.ownership_id=p.name AND c.channel_id=`tabRaven Channel Member`.channel_id)'}[doctype]
    return 'NOT EXISTS (SELECT 1 FROM `tabAssistant Personal Ownership` p WHERE ('+condition+') AND ('+denied+'))'


def bot_query(user=None):return _query('Raven Bot',user)
def user_query(user=None):return _query('Raven User',user)
def channel_query(user=None):return _query('Raven Channel',user)
def message_query(user=None):return _query('Raven Message',user)
def member_query(user=None):return _query('Raven Channel Member',user)
