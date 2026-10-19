"""Exact native metadata adapters. No arbitrary RPC proxy or broad role grant."""
import frappe

from . import config,personal_visibility as v,personal_ownership as o,personal_factories,personal_lifecycle,personal_queries as queries

NATIVE_OVERRIDES={
 'raven.api.raven_users.get_list':'raven_chat_bridge.personal_native_adapters.get_user_list',
 'raven.api.raven_channel.get_all_channels':'raven_chat_bridge.personal_native_adapters.get_all_channels',
 'raven.api.raven_channel.get_channels':'raven_chat_bridge.personal_native_adapters.get_channels',
 'raven.api.raven_channel.create_direct_message_channel':'raven_chat_bridge.personal_native_adapters.create_direct_message_channel'}


def ready():
    exists=getattr(frappe.db,'table_exists',None)
    return bool(callable(exists) and exists(o.OWNERSHIP,cached=False) and exists(o.CONVERSATION,cached=False))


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
    """Same current authority and relational predicate as the v2 QB seam."""
    if not ready():return ''
    return queries.native_condition(doctype,user)


def bot_query(user=None):return _query('Raven Bot',user)
def user_query(user=None):return _query('Raven User',user)
def channel_query(user=None):return _query('Raven Channel',user)
def message_query(user=None):return _query('Raven Message',user)
def member_query(user=None):return _query('Raven Channel Member',user)


def file_query(user=None):
    if not ready():return ''
    return queries.native_condition('File',user)


def mention_query(user=None):return reference_query('Raven Mention','parent',user)
def reaction_query(user=None):return reference_query('Raven Message Reaction','message',user)
def pin_query(user=None):return reference_query('Raven Pinned Messages','message_id',user)
def link_query(user=None):return reference_query('Raven Message Links','parent',user)


def reference_query(kind,field,user):
    if not ready():return ''
    condition=_query('Raven Message',user)
    return '`tab'+kind+'`.`'+field+'` IN (SELECT name FROM `tabRaven Message` WHERE '+condition+')'
