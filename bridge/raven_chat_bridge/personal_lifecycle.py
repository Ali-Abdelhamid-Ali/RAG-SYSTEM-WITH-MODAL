"""Inactive Frappe v16 Raven User mixin; private synchronous native factory only.

No hook activates this class yet. No global permission flags, role grants or
session mutation. Native hook/source and realtime acceptance remain mandatory.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType

import frappe

from . import personal_ownership as ownership,personal_subjects as subjects,personal_realtime as realtime,personal_queries as queries

_ISSUER=object()
_CAPABILITY=ContextVar('assistant_personal_native_lifecycle',default=None)
_DEFAULTS={'chat_style':'Simple','sort_channels_by':'Alphabetical Order','filter_recent_activity':1,'filter_joined_channels':0,'time_format':'12-hour',
           'link_previews':'Preview Card','hide_read_receipts':0,'quiet_hours_nudge':'No Nudge'}
_SYSTEM={'doctype','name','owner','creation','modified','modified_by','docstatus','idx','__islocal','__unsaved'}
_DISPLAY={'full_name','first_name'}


class _Lease:
    __slots__=('active','objects')
    def __init__(self):self.active=True;self.objects={}


@dataclass(frozen=True)
class _Capability:
    issuer: object
    assistant_id: str
    owner: str
    bot_id: str
    operation: str
    display: str
    baseline: object
    lease: object = None


def _binding(cap):
    if (type(cap) is not _Capability or cap.issuer is not _ISSUER
            or type(cap.lease) is not _Lease or not cap.lease.active):
        ownership.deny()
    if getattr(frappe.session,'user',None)!=cap.owner:
        ownership.deny()
    ownership.session_owner(mutation=True)
    row=frappe.get_doc(ownership.OWNERSHIP,cap.assistant_id,for_update=True)
    expected_state='active' if cap.operation=='display-sync' else 'pending'
    if (row.native_owner!=cap.owner or row.bot_id!=cap.bot_id or row.bot_raven_user!=cap.bot_id
            or row.assistant_id!=cap.assistant_id or row.site!=ownership.config.site()
            or row.state!=expected_state or row.ownership_version!=ownership.VERSION):
        ownership.deny()
    bot=frappe.get_doc('Raven Bot',cap.bot_id,for_update=True)
    if (bot.name!=cap.bot_id or bot.is_ai_bot or getattr(bot,'bot_functions',None)
            or getattr(bot,'student_user',None) or bot.bot_name!=cap.bot_id
            or getattr(bot,'openai_assistant_id',None) or getattr(bot,'openai_vector_store_id',None)):
        ownership.deny()
    return row


def _empty(value):
    return value is None or value=='' or value==0 or value==[] or value=={}


def _matches(doc,cap,permtype,user):
    if (getattr(doc,'doctype',None)!='Raven User' or user not in (None,cap.owner)
            or permtype!=('create' if cap.operation=='create' else 'write')):
        return False
    _binding(cap)
    if (doc.type!='Bot' or doc.bot!=cap.bot_id or getattr(doc,'user',None)
            or doc.enabled!=1 or getattr(doc,'name',None) not in (None,cap.bot_id)
            or doc.full_name!=cap.display or doc.first_name!=cap.display):
        ownership.deny()
    if (getattr(doc,'owner',None) not in (None,cap.owner)
            or getattr(doc,'modified_by',None) not in (None,cap.owner)
            or getattr(doc,'docstatus',0)!=0):
        ownership.deny()
    values=doc.as_dict()
    if cap.operation=='create':
        if not doc.is_new():
            ownership.deny()
        expected={'type':'Bot','bot':cap.bot_id,'enabled':1,'full_name':cap.display,'first_name':cap.display}
        for key,value in values.items():
            if key in _SYSTEM:
                continue
            if key in expected:
                if value!=expected[key]:ownership.deny()
            elif key in _DEFAULTS:
                if value not in (_DEFAULTS[key],str(_DEFAULTS[key])):ownership.deny()
            elif not _empty(value):
                ownership.deny()
    else:
        if doc.is_new() or doc.name!=cap.bot_id:
            ownership.deny()
        for key in set(values)|set(cap.baseline):
            if key not in {'modified','modified_by'}|_DISPLAY and values.get(key)!=cap.baseline.get(key):
                ownership.deny()
    return True


class PersonalRavenUserMixin:
    def on_trash(self):
        if realtime.managed(self):ownership.deny()
        return super().on_trash()

    @staticmethod
    def get_list(query):return query.where(queries.criterion('Raven User',frappe.qb.DocType('Raven User')))

    def notify_update(self):
        if not realtime.notify(self):return super().notify_update()

    def has_permission(self,permtype='read',*,debug=False,user=None):
        cap=_CAPABILITY.get()
        if cap is not None and _matches(self,cap,permtype,user):
            return True
        return super().has_permission(permtype,debug=debug,user=user)


@contextmanager
def _issued(binding,operation,display,baseline=None):
    if _CAPABILITY.get() is not None or operation not in ('create','provision-display','display-sync'):
        ownership.deny()
    cap=_Capability(_ISSUER,binding.assistant_id,binding.native_owner,binding.bot_id,operation,display,
                    MappingProxyType(dict(baseline or {})),_Lease())
    if operation=='create':
        # Factory checks the pending reservation before native Bot insertion;
        # each nested permission grant then verifies the now-persisted Bot too.
        if getattr(frappe.session,'user',None)!=binding.native_owner or binding.state!='pending':
            ownership.deny()
        ownership.session_owner(mutation=True)
        saved=frappe.get_doc(ownership.OWNERSHIP,binding.assistant_id,for_update=True)
        if (saved.native_owner!=binding.native_owner or saved.bot_id!=binding.bot_id
                or saved.state!='pending' or saved.bot_raven_user!=binding.bot_id):
            ownership.deny()
    else:
        # Native Bot display is updated immediately inside the capability;
        # nested Raven User permission checks verify the final expected display.
        if getattr(frappe.session,'user',None)!=binding.native_owner:
            ownership.deny()
        ownership.session_owner(mutation=True)
    token=_CAPABILITY.set(cap)
    try:
        yield
    finally:
        cap.lease.active=False
        _CAPABILITY.reset(token)


def _write_display(binding,display,operation):
    raven=frappe.get_doc('Raven User',binding.bot_raven_user,for_update=True)
    if (raven.name!=binding.bot_id or raven.type!='Bot' or raven.bot!=binding.bot_id
            or getattr(raven,'user',None) or raven.enabled!=1 or getattr(raven,'user_image',None)):
        ownership.deny()
    baseline=raven.as_dict()
    with _issued(binding,operation,display,baseline):
        raven.full_name=display
        raven.first_name=display
        raven.save()


def create_reserved_bot(binding,display):
    """UUID native unique label; human Raven User display has a second lease."""
    ownership.identifier(binding.bot_id)
    subjects.no_shares(subjects.ownership_targets(binding))
    with _issued(binding,'create',binding.bot_id):
        bot=frappe.get_doc({'doctype':'Raven Bot','bot_name':binding.bot_id,'is_ai_bot':0,
            'bot_functions':[],'allow_bot_to_write_documents':0,'enable_file_search':0,
            'enable_code_interpreter':0,'use_google_document_parser':0})
        _CAPABILITY.get().lease.objects['bot']=bot
        bot.insert(ignore_permissions=True,set_name=binding.bot_id)
        bot.reload()
        if (bot.name!=binding.bot_id or bot.raven_user!=binding.bot_id or bot.is_ai_bot
                or getattr(bot,'bot_functions',None)):
            ownership.deny()
    # Creation lease is revoked before display-only permission is issued.
    _write_display(binding,display,'provision-display')
    subjects.no_shares(subjects.ownership_targets(binding))
    return bot


def sync_display(binding,display):
    """Exact Raven User display-only write; native Bot label stays UUID forever."""
    ownership.checked(binding,binding.native_owner,binding.student_raven_user)
    _write_display(binding,display,'display-sync')


def admit_document(doc,operation):
    cap=_CAPABILITY.get()
    if cap is None:return False
    if type(cap) is not _Capability or cap.issuer is not _ISSUER or type(cap.lease) is not _Lease or not cap.lease.active:
        ownership.deny()
    if getattr(doc,'doctype',None)=='Raven User':
        mode=operation if operation in ('create','write') else ('create' if doc.is_new() else 'write')
        if operation in ('delete','on_trash','before_delete'):return False
        return _matches(doc,cap,mode,None)
    if getattr(doc,'doctype',None)!='Raven Bot' or cap.operation!='create':return False
    if operation in ('delete','on_trash','before_delete'):return False
    if doc is not cap.lease.objects.get('bot'):return False
    if getattr(frappe.session,'user',None)!=cap.owner:ownership.deny()
    ownership.session_owner(mutation=True)
    row=frappe.get_doc(ownership.OWNERSHIP,cap.assistant_id,for_update=True)
    if (row.state!='pending' or row.native_owner!=cap.owner or row.bot_id!=cap.bot_id
            or row.bot_raven_user!=cap.bot_id or row.site!=ownership.config.site()
            or doc.name!=cap.bot_id or doc.bot_name!=cap.bot_id or doc.is_ai_bot
            or getattr(doc,'bot_functions',None) or getattr(doc,'openai_assistant_id',None)
            or getattr(doc,'openai_vector_store_id',None) or getattr(doc,'student_user',None)):
        ownership.deny()
    return True
