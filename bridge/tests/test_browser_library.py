"""Actual bridge helpers with synthetic ORM/files; no live Frappe claim."""
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace as NS,ModuleType
from pathlib import Path
from response_double import ResponseDouble
import pytest
from test_student_isolation import isolated,A,B

class Row(dict):
    __getattr__=dict.get

@pytest.fixture
def library(isolated,monkeypatch,tmp_path):
    f=isolated.frappe
    wrappers=ModuleType('werkzeug.wrappers');wrappers.Response=ResponseDouble
    monkeypatch.setitem(sys.modules,'werkzeug.wrappers',wrappers)
    f.conf.update(raven_service_auth_mode='signed',raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True)
    events=importlib.import_module('raven_chat_bridge.events');module=importlib.import_module('raven_chat_bridge.browser_library')
    signatures=[]
    monkeypatch.setattr(events,'_require_callback_request',lambda **kw:signatures.append(kw))
    root=tmp_path.resolve();folder=root/'private/files';folder.mkdir(parents=True)
    target=folder/'own.pdf';content=b'%PDF-1.7\nprivate synthetic document\n';target.write_bytes(content)
    files={'/private/files/own.pdf':NS(name='file-a',owner=A,is_private=1,attached_to_doctype='Raven Message',attached_to_name='pdf-a',attached_to_field='file',file_url='/private/files/own.pdf',file_name='own.pdf',file_size=len(content),get_full_path=lambda:str(target))}
    isolated.messages['pdf-a']={'name':'pdf-a','owner':A,'channel_id':'thread-a','message_type':'File','is_bot_message':False,'file':'/private/files/own.pdf'}
    base=f.db.get_value
    def get_value(kind,filters,fields,**kw):
        if kind=='Raven Message' and isinstance(fields,list):return Row({k:isolated.messages.get(filters,{}).get(k) for k in fields})
        if kind=='File':return next((v.name for v in files.values() if all(getattr(v,k,None)==value for k,value in filters.items())),None)
        return base(kind,filters,fields,**kw)
    f.db.get_value=get_value;base_doc=f.get_doc
    f.get_doc=lambda kind,name=None:next(v for v in files.values() if v.name==name) if kind=='File' else base_doc(kind,name)
    f.get_site_path=lambda *parts:str(root.joinpath(*parts));f.local.response={}
    return NS(module=module,f=f,events=events,files=files,target=target,content=content,signatures=signatures,original=isolated)

@pytest.mark.parametrize('change',[{'owner':B},{'is_private':0},{'attached_to_name':'other'},{'attached_to_doctype':'Course Lesson'},{'attached_to_field':'instructor_notes'}])
def test_foreign_public_or_wrong_binding_denied_before_open(library,monkeypatch,change):
    for key,value in change.items():setattr(library.files['/private/files/own.pdf'],key,value)
    monkeypatch.setattr(library.module.os,'open',lambda *a,**kw:pytest.fail('forbidden PDF bytes opened'))
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert library.f.local.response=={}

def test_other_owner_source_denied_before_doc_or_bytes(library,monkeypatch):
    library.original.messages['pdf-a']['owner']=B
    monkeypatch.setattr(library.module.os,'open',lambda *a,**kw:pytest.fail('foreign bytes opened'))
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert library.original.reads==[]

def test_parent_allowed_but_current_thread_revoked_denies_before_source(library,monkeypatch):
    monkeypatch.setattr(library.events,'_has_current_channel_access',lambda owner,student,channel:channel=='parent-a')
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert library.original.reads==[]

def test_oversize_and_symlink_denied_before_bytes(library,monkeypatch):
    file=library.files['/private/files/own.pdf'];file.file_size=library.module.MAX_PDF_BYTES+1
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    file.file_size=len(library.content);link=library.target.with_name('link.pdf');link.symlink_to(library.target);file.get_full_path=lambda:str(link)
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')

def test_acl_revoked_during_read_never_exposes_bytes(library,monkeypatch):
    calls=[]
    def access(owner,student,channel):
        if channel=='parent-a':return True
        calls.append(channel);return len(calls)==1
    monkeypatch.setattr(library.events,'_has_current_channel_access',access)
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert library.f.local.response=={} and len(library.signatures)==1

def test_valid_read_is_bounded_binary_and_no_urls_or_owner_headers(library):
    response=library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert response.data==library.content and response.mimetype=='application/pdf'
    assert response.headers['Content-Length']==str(len(library.content))
    assert response.headers['X-Raven-Source-Message']=='pdf-a'
    assert '/private/files/' not in str(response.headers) and A not in str(response.headers)
    assert len(library.signatures)==1

def test_bad_signature_precedes_all_business_queries(library,monkeypatch):
    monkeypatch.setattr(library.events,'_require_callback_request',lambda **kw:(_ for _ in ()).throw(PermissionError()))
    with pytest.raises(PermissionError):library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert library.original.reads==[] and library.original.writes==[]


def test_native_relative_site_and_file_paths_keep_private_containment(library,monkeypatch):
    root=library.target.parents[2]
    monkeypatch.chdir(root.parent)
    library.f.get_site_path=lambda *parts:str(Path(root.name).joinpath(*parts))
    library.files['/private/files/own.pdf'].get_full_path=lambda:str(Path(root.name)/'private/files/own.pdf')
    response=library.module.read_pdf(owner_user_id=A,channel_id='thread-a',source_message_id='pdf-a')
    assert response.data==library.content
