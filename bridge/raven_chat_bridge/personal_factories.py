"""Private synchronous native DM/root/thread admission, never a pending-state grant."""
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass,field

import frappe

from . import personal_ownership as o,personal_conversations as conversations,storage,personal_subjects as subjects

_ISSUER=object()
_CURRENT=ContextVar('assistant_personal_factory',default=None)
ROOT_EVENT='assistant_conversation_open'

@dataclass
class _Lease:
    issuer:object
    operation:str
    assistant_id:str
    owner:str
    student:str
    bot:str
    parent:str|None=None
    conversation_id:str|None=None
    root:str|None=None
    channel:str|None=None
    channel_object:object=None
    systems:list=field(default_factory=list)
    active:bool=True


def _check(cap):
    if type(cap) is not _Lease or cap.issuer is not _ISSUER or not cap.active:
        o.deny()
    user,identity=o.session_owner(mutation=True)
    if user!=cap.owner or identity!=cap.student:o.deny()
    binding=frappe.get_doc(o.OWNERSHIP,cap.assistant_id,for_update=True)
    expected='pending' if cap.operation=='parent-dm' else 'active'
    if (binding.native_owner!=cap.owner or binding.student_raven_user!=cap.student
            or binding.bot_raven_user!=cap.bot or binding.state!=expected
            or binding.site!=o.config.site() or binding.ownership_version!=o.VERSION):o.deny()
    bot=frappe.get_doc('Raven Bot',binding.bot_id,for_update=True)
    if bot.is_ai_bot or bot.raven_user!=cap.bot or getattr(bot,'bot_functions',None):o.deny()
    if cap.operation=='conversation':
        record=frappe.get_doc(o.CONVERSATION,cap.conversation_id,for_update=True)
        if (record.state!='pending' or record.native_owner!=cap.owner or record.ownership_id!=cap.assistant_id
                or record.parent_channel_id!=cap.parent or record.root_message_id!=cap.root
                or record.channel_id!=cap.root or record.ownership_version!=binding.ownership_version):o.deny()
    return binding


@contextmanager
def _scope(binding,operation,record=None):
    if _CURRENT.get() is not None or operation not in ('parent-dm','conversation'):o.deny()
    cap=_Lease(_ISSUER,operation,binding.name,binding.native_owner,binding.student_raven_user,binding.bot_raven_user)
    if record is not None:
        cap.parent=binding.parent_channel_id;cap.root=record.root_message_id
        cap.conversation_id=record.name;cap.channel=record.channel_id
    _check(cap);token=_CURRENT.set(cap)
    try:yield cap
    finally:
        cap.active=False;_CURRENT.reset(token)


def _get(doc,key):return doc.get(key) if isinstance(doc,dict) else getattr(doc,key,None)


def admit(doc,operation):
    """True only for this live factory's exact native objects/bound IDs."""
    cap=_CURRENT.get()
    if cap is None:return False
    _check(cap)
    if operation not in {'create','write','read','validate','before_validate','before_insert','before_save','after_insert','on_update'}:
        return False
    kind=_get(doc,'doctype');name=_get(doc,'name')
    if kind=='Raven Channel':
        if cap.operation=='parent-dm':
            pair={cap.student,cap.bot}
            declared=_get(doc,'channel_name')
            if (not _get(doc,'is_direct_message') or _get(doc,'is_thread') or _get(doc,'is_self_message')
                    or _get(doc,'is_ai_thread') or _get(doc,'thread_bot') or _get(doc,'workspace')
                    or not isinstance(declared,str) or set(declared.split(' _ '))!=pair):o.deny()
            if operation!='create' and _get(doc,'type')!='Private':o.deny()
            if cap.channel_object is None:
                if operation not in {'create','before_validate','validate','before_insert','before_save'}:return False
                cap.channel_object=doc
            if doc is not cap.channel_object and (operation!='read' or not cap.channel or name!=cap.channel):return False
            if name:
                if cap.channel and cap.channel!=name:o.deny()
                cap.channel=name
            return True
        if (name not in (None,cap.root) or _get(doc,'channel_name')!=cap.root
                or not _get(doc,'is_thread') or not _get(doc,'is_dm_thread') or _get(doc,'is_direct_message')
                or _get(doc,'is_ai_thread') or _get(doc,'thread_bot') or _get(doc,'workspace')):return False
        if operation!='create' and _get(doc,'type')!='Private':o.deny()
        if cap.channel_object is None:
            if operation not in {'create','before_validate','validate','before_insert','before_save'}:return False
            cap.channel_object=doc
        if doc is not cap.channel_object and operation!='read':return False
        if name and name!=cap.root:o.deny()
        return True
    if kind=='Raven Channel Member':
        if not cap.channel or _get(doc,'channel_id')!=cap.channel or _get(doc,'user_id') not in {cap.student,cap.bot}:return False
        # A factory may create the exact pair, not retarget or repair an old row.
        before=doc.get_doc_before_save() if hasattr(doc,'get_doc_before_save') else None
        if before is not None:return False
        existing=o.current_rows('Raven Channel Member',{'channel_id':cap.channel},['user_id'],3)
        if len(existing)>2 or any(row['user_id'] not in {cap.student,cap.bot} for row in existing):o.deny()
        return True
    if kind=='Raven Message':
        if (_get(doc,'message_type')!='System' or _get(doc,'owner') not in (None,cap.owner)
                or _get(doc,'file') or _get(doc,'is_bot_message')):return False
        if cap.operation=='conversation' and name==cap.root:
            payload=_get(doc,'json')
            if isinstance(payload,str):
                try:payload=json.loads(payload)
                except (ValueError,TypeError):o.deny()
            return (_get(doc,'channel_id')==cap.parent and payload=={'event':ROOT_EVENT}
                    and _get(doc,'text')=='محادثة جديدة')
        if not cap.channel or _get(doc,'channel_id')!=cap.channel:return False
        payload=_get(doc,'json')
        if isinstance(payload,str):
            try:payload=json.loads(payload)
            except (ValueError,TypeError):return False
        if not isinstance(payload,dict) or payload.get('event') not in {'thread_created','members_added','user_joined'}:return False
        if not any(item is doc for item in cap.systems):
            if len(cap.systems)>=6:o.deny()
            cap.systems.append(doc)
        return True
    return False


def create_parent(binding):
    subjects.no_shares(subjects.ownership_targets(binding))
    with _scope(binding,'parent-dm') as cap:
        bot=frappe.get_doc('Raven Bot',binding.bot_id,for_update=True)
        channel=bot.create_direct_message_channel(binding.native_owner)
        if cap.channel is not None and cap.channel!=channel:o.deny()
        binding.parent_channel_id=channel
        # Native helper may reuse an existing exact DM; this is not adoption of
        # an arbitrary client channel and final topology must still pass.
        result=conversations.parent(binding)
        if result.name!=channel:o.deny()
        subjects.no_shares(subjects.ownership_targets(binding))
        return channel


def new_conversation(binding,request_id):
    o.identifier(request_id)
    key=storage.identity(o.config.site(),binding.name,'new-conversation',request_id)
    existing=o.one(o.CONVERSATION,{'creation_key':key},['name'])
    if existing:return conversations.validate(frappe.get_doc(o.CONVERSATION,existing['name'],for_update=True),binding)
    identifier=str(uuid.uuid4());root=str(uuid.uuid4())
    record=storage.insert(o.CONVERSATION,identifier,conversation_id=identifier,conversation_version=1,
        ownership_id=binding.name,ownership_version=binding.ownership_version,site=binding.site,
        native_owner=binding.native_owner,parent_channel_id=binding.parent_channel_id,
        root_message_id=root,channel_id=root,creation_key=key,state='pending')
    subjects.no_shares(subjects.conversation_targets(record))
    with _scope(binding,'conversation',record):
        message=frappe.get_doc({'doctype':'Raven Message','channel_id':binding.parent_channel_id,
            'message_type':'System','text':'محادثة جديدة','json':json.dumps({'event':ROOT_EVENT}),
            'owner':binding.native_owner,'is_bot_message':0})
        message.insert(set_name=root)
        from raven.api.threads import create_thread
        result=create_thread(message_id=root)
        if result!={'channel_id':binding.parent_channel_id,'thread_id':root}:o.deny()
    subjects.no_shares(subjects.conversation_targets(record))
    record.state='active'
    conversations.validate(record,binding)
    with storage.trusted():record.save(ignore_permissions=True)
    return record
