"""Native session/CSRF metadata entry. No browser Bearer or Backend dispatch."""
from urllib.parse import quote

import frappe

from . import config,personal_ownership as o,personal_conversations as conversations,personal_factories as factories,policy,storage


def _begin():
    config.reject_client_claims()
    if not config.personal_enabled():o.deny()
    storage.begin_fresh()
    policy.mutation(None)
    return o.session_owner(mutation=True)


def _path(owner,record=None):
    path='/raven/dm-channel/'+quote(owner.parent_channel_id,safe='')
    return path+'/thread/'+quote(record.channel_id,safe='') if record else path


@frappe.whitelist(methods=['POST'])
def open_assistant():
    _begin();binding=o.provision()
    return {'personal':True,'owner':o.projection(binding),'raven_path':_path(binding),
            'display_name':o.display_name(frappe.get_doc('User',binding.native_owner,for_update=True).full_name),
            'dispatch_enabled':False}


@frappe.whitelist(methods=['POST'])
def new_conversation(assistant_id,request_id):
    _begin();binding=o.current(lock=True,mutation=True)
    if assistant_id!=binding.assistant_id:o.deny()
    record=factories.new_conversation(binding,request_id)
    return {'conversation':conversations.projection(record.name),'raven_path':_path(binding,record),'dispatch_enabled':False}


@frappe.whitelist(methods=['POST'])
def list_conversations(assistant_id,cursor=None,limit=20):
    _begin();binding=o.current(lock=True,mutation=True)
    if assistant_id!=binding.assistant_id or type(limit) is not int or not 1<=limit<=50:o.deny()
    filters={'ownership_id':binding.name,'native_owner':binding.native_owner,'state':'active'}
    if cursor:
        o.identifier(cursor);filters['name']=['>',cursor]
    found=frappe.db.get_values(o.CONVERSATION,filters=filters,fieldname=['name'],as_dict=True,
        for_update=True,cache=False,limit=limit+1,order_by='name asc')
    items=[]
    for row in found[:limit]:
        record=conversations.resolve(row['name'])
        items.append({'conversation':conversations.projection(record.name),'raven_path':_path(binding,record)})
    return {'items':items,'next_cursor':found[limit-1]['name'] if len(found)>limit else None}
