"""Logical File provenance: independent verified uploads may share native bytes."""
import hashlib
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote

import frappe

from . import config,storage,personal_ownership as o,personal_visibility as v,personal_subjects as subjects,personal_queries as queries

DOCTYPE='Assistant Personal File'
_ISSUER=object()
_UPLOAD=ContextVar('personal_native_upload',default=None)

@dataclass
class _Admission:
    issuer:object
    owner:str
    channel:str
    active:bool=True
    object:object=None
    message:str|None=None


def ready():
    exists=getattr(frappe.db,'table_exists',None)
    return bool(callable(exists) and exists(DOCTYPE,cached=False))


def provenance(name):
    if not ready() or not name:return None
    rows=o.current_rows(DOCTYPE,{'native_file':name},['name'],2)
    if len(rows)>1:o.deny()
    return frappe.get_doc(DOCTYPE,rows[0]['name'],for_update=True) if rows else None


def checked(row):
    if not config.personal_enabled() or row.state!='active':o.deny()
    binding=o.current()
    if row.ownership_id!=binding.name or row.native_owner!=binding.native_owner or row.ownership_version!=binding.ownership_version:o.deny()
    message=subjects.require('Raven Message',row.message_id)
    if message.channel_id!=row.channel_id:o.deny()
    native=subjects.doc('File',row.native_file)
    if not native.is_private or native.content_hash!=row.content_hash or url_digest(native.file_url)!=row.url_digest:o.deny()
    return binding


def url_digest(url):
    if not isinstance(url,str) or not url or len(url)>2048:o.deny()
    return hashlib.sha256((config.site()+'\0'+unquote(url)).encode()).hexdigest()


def url_rows(url):
    if not ready() or not url:return []
    return o.current_rows(DOCTYPE,{'url_digest':url_digest(url)},['name','native_file','native_owner'],101)


@contextmanager
def upload_scope(channel):
    if _UPLOAD.get() is not None:o.deny()
    if not subjects.managed('Raven Channel',channel):yield;return
    subjects.require('Raven Channel',channel)
    user,_=o.session_owner(mutation=True)
    cap=_Admission(_ISSUER,user,channel);token=_UPLOAD.set(cap)
    try:yield
    finally:cap.active=False;_UPLOAD.reset(token)


def _admit(doc):
    cap=_UPLOAD.get()
    if type(cap) is not _Admission or cap.issuer is not _ISSUER or not cap.active:return False
    user,_=o.session_owner(mutation=True)
    if cap.owner!=user or not config.personal_enabled():o.deny()
    # Native uploader creates the own message before inserting its File. URL
    # reuse/copy is not a fresh upload; only server-received content is admitted.
    if doc.attached_to_doctype!='Raven Message' or not doc.attached_to_name or doc.file_url:return False
    message=subjects.require('Raven Message',doc.attached_to_name)
    if message.owner!=user or message.channel_id!=cap.channel:o.deny()
    if cap.object is None:cap.object=doc;cap.message=message.name
    return cap.object is doc and cap.message==message.name


def reference_guard(doc,method=None):
    if not ready():return
    for field in doc.meta.fields:
        if field.fieldtype not in {'Attach','Attach Image'}:continue
        value=doc.get(field.fieldname)
        if not value or not url_rows(value):continue
        # A URL is not authority. It must already be the bound File of this
        # exact current native message; a new ordinary document cannot steal it.
        if doc.doctype!='Raven Message':o.deny()
        own=False
        for row in url_rows(value):
            current=provenance(row['native_file'])
            if current.message_id==doc.name:
                checked(current);own=True
        if not own:o.deny()


class PersonalFileMixin:
    @staticmethod
    def get_list(query):return query.where(queries.criterion('File',frappe.qb.DocType('File')))

    def check_personal_access(self):
        row=provenance(self.name)
        if row is not None:checked(row)
        return row

    def is_downloadable(self):
        try:
            row=self.check_personal_access()
            if row is None and getattr(self,'file_url',None) and url_rows(self.file_url):return False
        except frappe.PermissionError:return False
        return super().is_downloadable()

    def get_content(self):
        row=provenance(getattr(self,'name',None))
        if row is not None:checked(row)
        elif getattr(self,'file_url',None) and url_rows(self.file_url):
            # No unbound alias can use an existing private blob as an origin.
            o.deny()
        return super().get_content()

    def before_insert(self):
        managed_message=(self.attached_to_doctype=='Raven Message' and self.attached_to_name
            and subjects.managed('Raven Message',self.attached_to_name)) if ready() else False
        if managed_message:
            if not _admit(self):o.deny()
            self.is_private=1
        elif ready() and getattr(self,'file_url',None) and url_rows(self.file_url):o.deny()
        return super().before_insert()

    def after_insert(self):
        parent=getattr(super(),'after_insert',None)
        if callable(parent):parent()
        cap=_UPLOAD.get()
        if cap is None or cap.object is not self:return
        if not cap.active or not self.is_private:o.deny()
        binding=o.current();subjects.no_shares([('File',self.name)])
        storage.insert(DOCTYPE,str(uuid.uuid4()),native_file=self.name,ownership_id=binding.name,
            ownership_version=binding.ownership_version,native_owner=binding.native_owner,
            message_id=cap.message,channel_id=cap.channel,url_digest=url_digest(self.file_url),
            content_hash=self.content_hash,state='active')

    def validate(self):
        row=provenance(getattr(self,'name',None))
        before=self.get_doc_before_save()
        if row is not None:
            checked(row)
            if not self.is_private:o.deny()
            if before and any(self.get(key)!=before.get(key) for key in ('file_url','content_hash','attached_to_doctype','attached_to_name')):o.deny()
        if ready() and before and (before.is_private!=self.is_private or before.file_url!=self.file_url):
            aliases=o.current_rows('File',{'content_hash':before.content_hash},['name'],101)
            if len(aliases)>=101:o.deny()
            if any(provenance(item['name']) is not None for item in aliases):o.deny()
        return super().validate()

    def create_attachment_copy(self,*args,**kwargs):
        if provenance(self.name) is not None:o.deny()
        return super().create_attachment_copy(*args,**kwargs)

    def make_thumbnail(self,*args,**kwargs):
        if provenance(self.name) is not None:o.deny()
        return super().make_thumbnail(*args,**kwargs)

    def unzip(self):
        if provenance(self.name) is not None:o.deny()
        return super().unzip()

    def on_trash(self):
        if provenance(self.name) is not None:o.deny()
        method=getattr(super(),'on_trash',None)
        if callable(method):return method()

    def notify_update(self):
        row=provenance(getattr(self,'name',None))
        if row is None:return super().notify_update()
        name=row.name
        def emit():
            current=frappe.get_doc(DOCTYPE,name,for_update=True)
            try:checked(current)
            except frappe.PermissionError:return
            frappe.publish_realtime('doc_update',{'doctype':'File','name':self.name,'modified':str(self.modified)},user=current.native_owner)
        frappe.db.after_commit.add(emit)

    def create_attachment_record(self):
        # Native Attachment comments contain private URLs and publish via a
        # separate Comment lifecycle. Raven already renders its own File row.
        cap=_UPLOAD.get()
        if provenance(getattr(self,'name',None)) is not None or (cap is not None and cap.active and cap.object is self):return
        return super().create_attachment_record()


def guard_optimization(name):
    """Before native whitelisted File.optimize_file can overwrite shared bytes."""
    native=subjects.doc('File',name)
    if provenance(name) is not None:o.deny()
    if ready() and native.content_hash:
        aliases=o.current_rows('File',{'content_hash':native.content_hash},['name'],101)
        if len(aliases)>=101 or any(provenance(row['name']) is not None for row in aliases):o.deny()
