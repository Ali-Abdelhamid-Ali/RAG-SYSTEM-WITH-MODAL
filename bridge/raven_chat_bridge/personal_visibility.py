"""Inactive managed-only classification from persistent native bindings.

No RPC/hook is activated here. Pending factory admission is deliberately NOT an
active-owner grant; its narrow integration seam remains required separately.
"""
import frappe

from . import config, personal_conversations as conversations, personal_ownership as ownership

FIELDS=['name','native_owner','bot_id','bot_raven_user','state']
KINDS={'Raven Bot','Raven User','Raven Channel','Raven Channel Member','Raven Message'}


def value(doc,key):
    return doc.get(key) if isinstance(doc,dict) else getattr(doc,key,None)


def rows(doctype,filters,fields,limit=2):
    found=ownership.current_rows(doctype,filters,fields,limit)
    if len(found)>=limit:
        ownership.deny()
    return found


def mapping(selectors,field=None):
    if not isinstance(selectors,(list,set,tuple)) or len(selectors)>100:
        ownership.deny()
    selectors=[v for v in selectors if isinstance(v,str) and v]
    found={}
    for key in ([field] if field else ['bot_id','bot_raven_user']):
        if key not in ('bot_id','bot_raven_user'):
            ownership.deny()
        if selectors:
            for row in rows(ownership.OWNERSHIP,{key:['in',selectors]},FIELDS,101):
                if row['name'] in found and found[row['name']]!=row:
                    ownership.deny()
                found[row['name']]=row
    return list(found.values())


def allow(found,user):
    if any(row['native_owner']!=user or row['state']!='active' for row in found):
        ownership.deny()


def images(doc):
    """Candidate + locked persisted row + native server before-image, never client JSON."""
    result=[doc];kind=value(doc,'doctype');name=value(doc,'name')
    if kind not in KINDS:
        return result
    if isinstance(name,str) and name:
        if rows(kind,{'name':name},['name']):
            result.append(frappe.get_doc(kind,name,for_update=True))
    before=getattr(doc,'get_doc_before_save',None)
    if callable(before):
        previous=before()
        if previous is not None:
            if value(previous,'doctype')!=kind or value(previous,'name')!=name:
                ownership.deny()
            result.append(previous)
    return result


def persistent_channel(channel_id):
    """Flat typed lookup, not an ancestry traversal or a native ACL grant."""
    owners=set();threads=set()
    if isinstance(channel_id,str) and channel_id:
        owners.update(row['name'] for row in rows(ownership.OWNERSHIP,{'parent_channel_id':channel_id},FIELDS))
        for row in rows(ownership.CONVERSATION,{'channel_id':channel_id},['name','ownership_id']):
            threads.add(row['name']);owners.add(row['ownership_id'])
    return owners,threads


def classify_channel(doc):
    owners,threads=persistent_channel(value(doc,'name'))
    owners.update(row['name'] for row in mapping([value(doc,'thread_bot')],'bot_id'))
    owners.update(row['name'] for row in mapping([value(doc,'dm_user_1'),value(doc,'dm_user_2')],'bot_raven_user'))
    root_id=value(doc,'channel_name')
    if value(doc,'is_thread') and isinstance(root_id,str) and root_id:
        for row in rows(ownership.CONVERSATION,{'root_message_id':root_id},['name','ownership_id']):
            threads.add(row['name']);owners.add(row['ownership_id'])
        roots=rows('Raven Message',{'name':root_id},['name'])
        if roots:
            root=frappe.get_doc('Raven Message',root_id,for_update=True)
            # The immediate root channel may be a registered personal parent or
            # ordinary conversation. Never recurse through unmanaged ancestry.
            found,other=persistent_channel(root.channel_id)
            owners.update(found);threads.update(other)
        elif owners:
            ownership.deny()
    return owners,threads


def classify(doc):
    """Persistent IDs + one immediate parent; no depth/overflow allow or refusal."""
    kind=value(doc,'doctype');name=value(doc,'name');owners=set();threads=set()
    if kind=='Raven Bot':
        owners.update(row['name'] for row in mapping([name],'bot_id'))
    elif kind=='Raven User':
        owners.update(row['name'] for row in mapping([name],'bot_raven_user'))
        owners.update(row['name'] for row in mapping([value(doc,'bot')],'bot_id'))
    elif kind=='Raven Channel':
        return classify_channel(doc)
    elif kind in ('Raven Message','Raven Channel Member'):
        if kind=='Raven Message' and name:
            for row in rows(ownership.CONVERSATION,{'root_message_id':name},['name','ownership_id']):
                threads.add(row['name']);owners.add(row['ownership_id'])
        if kind=='Raven Channel Member':
            owners.update(row['name'] for row in mapping([value(doc,'user_id')],'bot_raven_user'))
        channel_id=value(doc,'channel_id')
        if isinstance(channel_id,str) and channel_id:
            channel=frappe.get_doc('Raven Channel',channel_id,for_update=True)
            found,other=classify_channel(channel)
            owners.update(found);threads.update(other)
    return owners,threads


def graph(doc):
    owners=set();threads=set();snapshots=images(doc)
    for image in snapshots:
        found,other=classify(image);owners.update(found);threads.update(other)
    return owners,threads,snapshots


def checked_graph(owners,threads,*,mutation=False,user=None):
    if not config.personal_enabled():
        ownership.deny()
    actor=getattr(frappe.session,'user',None)
    if user is not None and user!=actor:
        ownership.deny()
    actor,identity=ownership.session_owner(mutation=mutation)
    if len(owners)!=1:
        ownership.deny()
    binding=frappe.get_doc(ownership.OWNERSHIP,next(iter(owners)),for_update=True)
    ownership.checked(binding,actor,identity)
    records=[]
    for name in sorted(threads):
        record=frappe.get_doc(ownership.CONVERSATION,name,for_update=True)
        records.append(conversations.validate(record,binding))
    return binding,records


def channel_shape(doc,binding,records):
    name=value(doc,'name')
    if name==binding.parent_channel_id:
        if (value(doc,'is_direct_message')!=1 or value(doc,'is_thread') or value(doc,'is_self_message')
                or value(doc,'is_ai_thread') or value(doc,'is_dm_thread') or value(doc,'thread_bot')
                or value(doc,'type')!='Private' or value(doc,'workspace')
                or {value(doc,'dm_user_1'),value(doc,'dm_user_2')}!={binding.student_raven_user,binding.bot_raven_user}):
            ownership.deny()
        return
    record=next((r for r in records if r.channel_id==name),None)
    if (record is None or value(doc,'channel_name')!=record.root_message_id
            or value(doc,'is_thread')!=1 or value(doc,'is_dm_thread')!=1 or value(doc,'is_ai_thread')
            or value(doc,'is_direct_message') or value(doc,'is_self_message') or value(doc,'thread_bot')
            or value(doc,'type')!='Private' or value(doc,'workspace')):
        ownership.deny()


def candidate(doc,binding,records):
    kind=value(doc,'doctype')
    if kind=='Raven Channel':
        channel_shape(doc,binding,records)
    elif kind=='Raven Channel Member':
        channel=frappe.get_doc('Raven Channel',value(doc,'channel_id'),for_update=True)
        channel_shape(channel,binding,records)
        if value(doc,'user_id') not in {binding.student_raven_user,binding.bot_raven_user}:
            ownership.deny()
    elif kind=='Raven Message':
        channel=frappe.get_doc('Raven Channel',value(doc,'channel_id'),for_update=True)
        channel_shape(channel,binding,records)
        record=next((r for r in records if r.root_message_id==value(doc,'name')),None)
        if record and (value(doc,'channel_id')!=binding.parent_channel_id or value(doc,'owner')!=binding.native_owner
                       or not value(doc,'is_thread') or value(doc,'is_bot_message')):
            ownership.deny()
    elif kind=='Raven Bot':
        if (value(doc,'name')!=binding.bot_id or value(doc,'bot_name')!=binding.bot_id
                or value(doc,'is_ai_bot') or value(doc,'bot_functions') or value(doc,'student_user')
                or value(doc,'openai_assistant_id') or value(doc,'openai_vector_store_id')):
            ownership.deny()
    elif kind=='Raven User':
        if (value(doc,'name')!=binding.bot_raven_user or value(doc,'bot')!=binding.bot_id
                or value(doc,'type')!='Bot' or value(doc,'user') or value(doc,'enabled')!=1):
            ownership.deny()


def filter_users(native_rows):
    if not isinstance(native_rows,list) or len(native_rows)>10000:
        ownership.deny()
    result=[];actor=getattr(frappe.session,'user',None);eligible=None
    for offset in range(0,len(native_rows),100):
        batch=native_rows[offset:offset+100]
        if any(not isinstance(row,dict) or not isinstance(row.get('name'),str) for row in batch):
            ownership.deny()
        found=mapping([row['name'] for row in batch],'bot_raven_user')
        permitted=set()
        for row in found:
            if config.personal_enabled() and row['native_owner']==actor and row['state']=='active':
                if eligible is None:
                    try:
                        ownership.session_owner();eligible=True
                    except frappe.PermissionError:
                        eligible=False
                if eligible:permitted.add(row['bot_raven_user'])
        hidden={row['bot_raven_user'] for row in found}-permitted
        result.extend(dict(row) for row in batch if row['name'] not in hidden)
    return result


def deletion(doctype, name, ptype=None, method=None):
    if ptype!='delete' and method not in {'on_trash','before_delete','before_trash'}:
        return False
    if doctype in {'Raven Bot','Raven User','Raven Channel','Raven Channel Member'}:
        return True
    return doctype=='Raven Message' and bool(rows(ownership.CONVERSATION,{'root_message_id':name},['name']))


def guard_document(doc,ptype=None,user=None,**kwargs):
    if value(doc,'doctype') not in KINDS:
        return None
    owners,threads,snapshots=graph(doc)
    if not owners:
        return None
    if deletion(value(doc,'doctype'),value(doc,'name'),ptype,kwargs.get('method')):
        ownership.deny()
    binding,records=checked_graph(owners,threads,user=user)
    for image in snapshots:candidate(image,binding,records)
    if value(doc,'doctype')=='Raven Channel Member':
        for previous in snapshots[1:]:
            if any(value(previous,key)!=value(doc,key) for key in ('channel_id','user_id')):
                ownership.deny()
    return None


def guard_dm_target(user_id):
    found=mapping([user_id])
    if not found:return None
    actor,_=ownership.session_owner(mutation=True)
    allow(found,actor)
    checked_graph({row['name'] for row in found},set(),mutation=True)
    return None


def guard_member(doc,method=None):
    owners,threads,snapshots=graph(doc)
    if not owners:return None
    if deletion(value(doc,'doctype'),value(doc,'name'),method=method):
        ownership.deny()
    binding,records=checked_graph(owners,threads,mutation=True)
    for image in snapshots:candidate(image,binding,records)
    for previous in snapshots[1:]:
        if any(value(previous,key)!=value(doc,key) for key in ('channel_id','user_id')):
            ownership.deny()
    return None
