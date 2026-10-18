"""Owner/channel signed library metadata and bounded private Raven PDF reads."""
import base64
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import stat
import frappe
from . import events, pilot_scope
from .browser_handoff import browser_dispatch_enabled
from .library_actions import _filename
from .library_selection import _validate_selection, _encode_snapshot, _decode_snapshot
from .provisioning import LIBRARY_CHAT_SELECTION_FIELD, LIBRARY_SELECTION_MESSAGE_FIELD, require_library_selection_custom_fields
from .service_auth import service_purpose

MAX_PDF_BYTES=50*1024*1024
LIMIT=32
CLEAR={"courses":[]}

def _authorize(owner, channel, purpose="native-read"):
    events._require_callback_request(purpose=service_purpose(purpose),owner_user_id=owner,channel_id=channel)
    pilot_scope.deny_optional_feature()
    if not browser_dispatch_enabled() or not events._feature_enabled():
        raise frappe.PermissionError("Browser library is unavailable")
    pair=events._student_and_bot(owner)
    if pair is None or not events._has_current_channel_access(owner,pair[0],channel):
        raise frappe.PermissionError("Assistant channel is unavailable")
    record=frappe.get_doc("Raven Channel",channel)
    if events._is_owned_parent_dm(record,pair[0],pair[1]):return
    bot=events._authorized_thread_bot(owner,channel)
    if bot is None or bot.name!=pair[1].name:
        raise frappe.PermissionError("Assistant channel is unavailable")

def save_selection(*, owner_user_id, channel_id, courses):
    _authorize(owner_user_id,channel_id,"result-write")
    require_library_selection_custom_fields()
    # Empty is a deliberate server-owned clear marker, not a fallback to a
    # previously chosen API conversation course. Public legacy validators keep
    # their one-to-eight bound; only this signed preference port may clear.
    if type(courses)is not list:raise frappe.ValidationError("Invalid library selection")
    selection=CLEAR if courses==[] else _validate_selection({"courses":courses})
    frappe.db.get_value("Raven Channel",channel_id,LIBRARY_CHAT_SELECTION_FIELD,for_update=True)
    frappe.db.set_value("Raven Channel",channel_id,LIBRARY_CHAT_SELECTION_FIELD,_encode_snapshot(selection),update_modified=False)
    return {"schema_version":1,"channel_id":channel_id,"saved":True}

def preference(*, owner_user_id, channel_id):
    _authorize(owner_user_id,channel_id)
    require_library_selection_custom_fields()
    raw=frappe.db.get_value("Raven Channel",channel_id,LIBRARY_CHAT_SELECTION_FIELD)
    value=_decode_snapshot(raw) if raw else None
    courses=None if value is None else value.get('courses',[value])
    return {'schema_version':1,'owner_user_id':owner_user_id,'channel_id':channel_id,'courses':courses}

def capture_source_preference(*, source, owner, channel, question):
    """Native insert transaction only; never read a preference at queued send."""
    if not browser_dispatch_enabled():return
    if source is None:raise frappe.PermissionError("Native source is required")
    if getattr(source,LIBRARY_SELECTION_MESSAGE_FIELD,None):return
    pair=events._student_and_bot(owner)
    if (pair is None or not events._has_current_channel_access(owner,pair[0],channel)
            or events._authorized_request(channel,owner,source.name,question) is None):
        raise frappe.PermissionError("Native source is unavailable")
    parent=getattr(source,"channel_id",None)
    # This is the source's native storage channel. The verified thread resolver
    # above proves root->parent when the first question remains in its DM.
    saved=frappe.db.get_value("Raven Channel",parent,LIBRARY_CHAT_SELECTION_FIELD,for_update=True)
    if not saved:return
    selection=_decode_snapshot(saved)
    snapshot=_encode_snapshot(selection)
    if parent != channel:
        # The root lives in the parent DM; freeze its preference on the newly
        # created own thread in the same insert transaction, before any ack.
        current=frappe.db.get_value("Raven Channel",channel,LIBRARY_CHAT_SELECTION_FIELD,for_update=True)
        if not current:
            frappe.db.set_value("Raven Channel",channel,LIBRARY_CHAT_SELECTION_FIELD,snapshot,update_modified=False)
    frappe.db.set_value("Raven Message",source.name,LIBRARY_SELECTION_MESSAGE_FIELD,snapshot,update_modified=False)
    setattr(source,LIBRARY_SELECTION_MESSAGE_FIELD,snapshot)

def _pdf_metadata(owner, channel, message):
    # Metadata equality is exact after ORM lookup (database collation may not be).
    row=frappe.db.get_value("Raven Message",message,["owner","channel_id","message_type"],as_dict=True)
    if not row or row.owner!=owner or row.channel_id!=channel or str(row.message_type).lower()!="file":
        raise frappe.PermissionError("Private attachment is unavailable")
    source=frappe.get_doc("Raven Message",message)
    url=getattr(source,'file',None)
    if (getattr(source,'name',None)!=message or getattr(source,'owner',None)!=owner
            or getattr(source,'channel_id',None)!=channel or getattr(source,'is_bot_message',False)
            or str(getattr(source,'message_type','')).lower()!='file'
            or not isinstance(url,str) or not url.startswith('/private/files/') or len(url)>512):
        raise frappe.PermissionError("Private attachment is unavailable")
    wanted={'file_url':url,'owner':owner,'is_private':1,'attached_to_doctype':'Raven Message',
        'attached_to_name':message,'attached_to_field':'file'}
    file_id=frappe.db.get_value('File',wanted,'name')
    if not isinstance(file_id,str) or not file_id:raise frappe.PermissionError("Private attachment is unavailable")
    file_doc=frappe.get_doc('File',file_id)
    if getattr(file_doc,'name',None)!=file_id or any(getattr(file_doc,k,None)!=v for k,v in wanted.items()):
        raise frappe.PermissionError("Private attachment is unavailable")
    filename=_filename(file_doc,source)
    size=getattr(file_doc,"file_size",None)
    url=getattr(file_doc,"file_url",None)
    if (not filename.lower().endswith('.pdf') or type(size)is not int or not 0<size<=MAX_PDF_BYTES
            or not isinstance(url,str) or not url.startswith('/private/files/')):
        raise frappe.PermissionError("Private PDF is unavailable")
    return file_doc,filename,size

def attachments(*, owner_user_id, channel_id, cursor=None):
    _authorize(owner_user_id,channel_id)
    if cursor is not None and (type(cursor)is not str or not 0<len(cursor)<=140 or cursor!=cursor.strip() or any(ord(c)<32 for c in cursor)):
        raise frappe.ValidationError("Invalid attachment cursor")
    filters={"owner":owner_user_id,"channel_id":channel_id,"message_type":"File","is_bot_message":0,"file":["like","%.pdf"]}
    if cursor is not None:filters['name']=[">",cursor]
    rows=frappe.get_all("Raven Message",filters=filters,fields=["name","owner","channel_id"],order_by="name asc",limit_page_length=LIMIT+1)
    if len(rows)>LIMIT+1:raise frappe.PermissionError("Attachment bound exceeded")
    items=[]
    for row in rows[:LIMIT]:
        if row.get('owner')!=owner_user_id or row.get('channel_id')!=channel_id:
            raise frappe.PermissionError("Private attachment is unavailable")
        file_doc,filename,size=_pdf_metadata(owner_user_id,channel_id,row['name'])
        items.append({'source_message_id':row['name'],'filename':filename,'byte_size':size})
    return {'schema_version':1,'owner_user_id':owner_user_id,'channel_id':channel_id,'items':items,
        'next_cursor':items[-1]['source_message_id'] if len(rows)>LIMIT else None}

def read_pdf(*, owner_user_id, channel_id, source_message_id):
    _authorize(owner_user_id,channel_id)
    file_doc,filename,size=_pdf_metadata(owner_user_id,channel_id,source_message_id)
    getter=getattr(file_doc,'get_full_path',None)
    if not callable(getter):raise frappe.PermissionError("Private PDF is unavailable")
    # Frappe.init defaults sites_path='.' and get_site_path joins it without
    # abspath. Normalize against the trusted worker/request process cwd; keep
    # symlink-chain checks before resolve and exact private-root containment.
    base=Path(frappe.get_site_path('private','files')).absolute()
    target=Path(getter()).absolute()
    if (any(p.is_symlink() for p in (target,*target.parents))
            or not target.resolve().is_relative_to(base.resolve())):
        raise frappe.PermissionError("Private PDF is unavailable")
    fd=os.open(target,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size!=size or info.st_size>MAX_PDF_BYTES:
            raise frappe.PermissionError("Private PDF changed")
        content=io.BytesIO();digest=sha256()
        with os.fdopen(fd,'rb',closefd=False) as stream:
            while chunk:=stream.read(65536):
                if content.tell()+len(chunk)>size or content.tell()+len(chunk)>MAX_PDF_BYTES:
                    raise frappe.PermissionError("Private PDF bound exceeded")
                digest.update(chunk);content.write(chunk)
        raw=content.getvalue()
        after=os.fstat(fd)
        if len(raw)!=size or not raw.startswith(b'%PDF-') or (info.st_ino,info.st_size,info.st_mtime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns):
            raise frappe.PermissionError("Private PDF changed")
    finally:os.close(fd)
    # Re-prove metadata/ACL after a bounded disk read, before exposing bytes.
    _authorize_current(owner_user_id,channel_id)
    current,current_name,current_size=_pdf_metadata(owner_user_id,channel_id,source_message_id)
    if current.name!=file_doc.name or current_name!=filename or current_size!=size or Path(current.get_full_path()).absolute()!=target:
        raise frappe.PermissionError("Private PDF changed")
    # Native handler.handle passes an actual Werkzeug Response through; the
    # download dict builder does NOT copy arbitrary response['headers'].
    from werkzeug.wrappers import Response
    return Response(raw,status=200,mimetype='application/pdf',headers={
        'Content-Length':str(size),'Content-Disposition':'attachment; filename="private-study.pdf"',
        'X-Raven-Source-Message':source_message_id,'X-Raven-Source-Channel':channel_id,
        'X-Raven-File-SHA256':digest.hexdigest(),'X-Raven-File-Name':base64.urlsafe_b64encode(filename.encode()).decode().rstrip('='),
        'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})


def _authorize_current(owner,channel):
    # Rechecking the same HTTP signature would consume its nonce twice. Only
    # the native ACL proof is repeated after the signed entrypoint verified it.
    pair=events._student_and_bot(owner)
    if pair is None or not events._has_current_channel_access(owner,pair[0],channel):
        raise frappe.PermissionError("Assistant channel is unavailable")
    record=frappe.get_doc('Raven Channel',channel)
    if not events._is_owned_parent_dm(record,pair[0],pair[1]):
        bot=events._authorized_thread_bot(owner,channel)
        if bot is None or bot.name!=pair[1].name:raise frappe.PermissionError("Assistant channel is unavailable")
