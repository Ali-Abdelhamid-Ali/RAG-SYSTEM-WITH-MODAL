"""Public browser ports, real signatures and helpers over synthetic native ORM.

The fixture shares the signed callback/identity contract's native topology and
in-memory nonce store. No authorization helper or browser helper is replaced.
These are offline handler/ORM contracts, not a live Frappe transaction proof.
"""
import importlib
import json
import types

import httpx
import pytest

from scr.shared.service_auth import ServicePurpose, sign_service_request
from .test_backend_bridge_contracts import AUTHORITY, CHANNEL, OWNER, SITE, wire_bridge

PORTS=(
    ('native_browser_pending_handoffs','native-read'),
    ('save_browser_library_selection','result-write'),
    ('native_browser_pdf_attachments','native-read'),
    ('native_browser_library_preference','native-read'),
)
COURSE={'course_ref':'lms-course/'+'a'*64,'chapter_refs':['chapter-b','chapter-a'],'private_resource_ids':[]}


class Row(dict):
    __getattr__=dict.get


@pytest.fixture
def public_ports(wire_bridge,monkeypatch):
    w=wire_bridge;f=w.frappe
    f.conf.update(raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True)
    api=importlib.import_module('raven_chat_bridge.api')
    provisioning=importlib.import_module('raven_chat_bridge.provisioning')
    saved={};files={};queries=[];writes=[]
    original_value=f.db.get_value;original_set=f.db.set_value
    original_all=f.get_all;original_doc=f.get_doc
    def get_value(doctype,name,fields,**kw):
        if doctype=='Custom Field':
            spec=next(spec for spec in provisioning._LIBRARY_SELECTION_FIELDS
                      if spec['dt']==name['dt'] and spec['fieldname']==name['fieldname'])
            return {field:spec.get(field)for field in fields}
        if doctype=='Raven Channel':
            assert fields==provisioning.LIBRARY_CHAT_SELECTION_FIELD
            queries.append(('preference',name,dict(kw)))
            return saved.get(name)
        if doctype=='File':
            assert fields=='name'
            return next((key for key,value in files.items()if all(getattr(value,k,None)==v for k,v in name.items())),None)
        value=original_value(doctype,name,fields,**kw)
        return Row(value)if isinstance(value,dict)else value
    def set_value(doctype,name,fields,value=None,**kw):
        if doctype=='Raven Channel':
            assert fields==provisioning.LIBRARY_CHAT_SELECTION_FIELD and kw=={'update_modified':False}
            saved[name]=value;writes.append((name,fields,value))
        else:original_set(doctype,name,fields,**kw)
    def get_all(doctype,**kw):
        if doctype!='Raven Message':return original_all(doctype,**kw)
        queries.append(('messages',kw));filters=kw['filters'];selected=[]
        for row in w.messages.values():
            match=True
            for key,wanted in filters.items():
                value=row.get(key)
                if isinstance(wanted,(tuple,list)):
                    op,operand=wanted
                    match &= (value in operand if op=='in'else value>operand if op=='>'else isinstance(value,str)and value.endswith('.pdf'))
                else:match &= value==wanted
            if match:selected.append(row)
        return [Row({field:row.get(field)for field in kw['fields']})for row in sorted(selected,key=lambda row:row['name'])[:kw['limit_page_length']]]
    f.db.get_value=get_value;f.db.set_value=set_value;f.get_all=get_all
    f.get_doc=lambda doctype,name=None:files[name]if doctype=='File'else original_doc(doctype,name)
    def invoke(name,*,owner=OWNER,signed_owner=None,purpose=None,**arguments):
        purpose=purpose or dict(PORTS)[name]
        payload={'owner_user_id':owner,'channel_id':CHANNEL,**arguments}
        if name=='save_browser_library_selection'and'courses'not in payload:payload['courses']=[]
        body=json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()
        url=f'https://{AUTHORITY}/api/method/raven_chat_bridge.api.{name}'
        headers=sign_service_request(settings=w.auth,purpose=ServicePurpose(purpose),site=SITE,
            method='POST',transport_url=url,body=body,owner_user_id=signed_owner or owner,channel_id=CHANNEL)
        request=httpx.Request('POST',url,headers=headers,content=body)
        f.request=types.SimpleNamespace(method='POST',is_secure=True,path=request.url.path,query_string=b'',
            headers=request.headers,get_data=lambda **kw:request.content)
        return getattr(api,name)(**json.loads(request.content))
    return types.SimpleNamespace(wire=w,api=api,invoke=invoke,saved=saved,files=files,queries=queries,writes=writes,provisioning=provisioning)


def add_pending(p,index,*,owner=OWNER,channel=CHANNEL,state='pending'):
    name=f'pending-{index:03}'
    p.wire.messages[name]={'name':name,'owner':owner,'rag_chat_handoff_channel_id':channel,
        'rag_chat_handoff_state':state,'rag_chat_source_revision':index+1}
    return name


def add_pdf(p,*,name='pdf-a',owner=OWNER):
    url=f'/private/files/{name}.pdf'
    p.wire.messages[name]={'name':name,'owner':owner,'channel_id':CHANNEL,'message_type':'File','is_bot_message':0,'file':url}
    file=types.SimpleNamespace(name='file-'+name,owner=owner,is_private=1,attached_to_doctype='Raven Message',
        attached_to_name=name,attached_to_field='file',file_url=url,file_name=name+'.pdf',file_size=37)
    p.files[file.name]=file
    return file


def test_native_browser_pending_handoffs_returns_bounded_owned_revision_pages(public_ports):
    p=public_ports
    for index in range(33):add_pending(p,index,state='retryable' if index % 2 else 'pending')
    add_pending(p,70,owner='foreign@example.invalid');add_pending(p,71,state='delivered')
    first=p.invoke('native_browser_pending_handoffs')
    assert first=={'schema_version':1,'owner_user_id':OWNER,'channel_id':CHANNEL,
        'items':[{'question_message_id':f'pending-{i:03}','source_revision':i+1}for i in range(32)],'next_cursor':'pending-031'}
    assert p.invoke('native_browser_pending_handoffs',cursor=first['next_cursor'])['items']==[{'question_message_id':'pending-032','source_revision':33}]
    query=[q[1]for q in p.queries if q[0]=='messages'][-1]
    assert query['filters']['name']==('>','pending-031')and query['limit_page_length']==33
    assert p.writes==[]


def test_save_browser_library_selection_persists_validated_snapshot_and_explicit_clear(public_ports):
    p=public_ports
    assert p.invoke('save_browser_library_selection',courses=[COURSE])=={'schema_version':1,'channel_id':CHANNEL,'saved':True}
    stored=json.loads(p.saved[CHANNEL]);stored_course=stored['courses'][0]
    assert stored_course=={**COURSE,'chapter_refs':['chapter-a','chapter-b']}
    assert p.queries[-1]==('preference',CHANNEL,{'for_update':True})and len(p.writes)==1
    p.invoke('save_browser_library_selection',courses=[])
    assert json.loads(p.saved[CHANNEL])=={'courses':[]}
    assert set(p.saved)=={CHANNEL}


def test_native_browser_library_preference_reads_saved_snapshot_and_distinguishes_clear(public_ports):
    p=public_ports
    assert p.invoke('native_browser_library_preference')['courses']is None
    p.invoke('save_browser_library_selection',courses=[COURSE])
    result=p.invoke('native_browser_library_preference')
    assert result=={'schema_version':1,'owner_user_id':OWNER,'channel_id':CHANNEL,
        'courses':[{**COURSE,'chapter_refs':['chapter-a','chapter-b']}]}
    p.invoke('save_browser_library_selection',courses=[])
    assert p.invoke('native_browser_library_preference')['courses']==[]


def test_native_browser_pdf_attachments_returns_only_verified_owned_pdf_metadata(public_ports):
    p=public_ports;add_pdf(p);add_pdf(p,name='pdf-foreign',owner='foreign@example.invalid')
    assert p.invoke('native_browser_pdf_attachments')=={'schema_version':1,'owner_user_id':OWNER,
        'channel_id':CHANNEL,'items':[{'source_message_id':'pdf-a','filename':'pdf-a.pdf','byte_size':37}],'next_cursor':None}
    assert p.invoke('native_browser_pdf_attachments',cursor='pdf-a')['items']==[]
    assert '/private/files/'not in repr(p.invoke('native_browser_pdf_attachments'))and p.writes==[]


@pytest.mark.parametrize('port,purpose',PORTS)
def test_public_port_rejects_wrong_signed_owner_before_business_reads_or_write(public_ports,port,purpose):
    p=public_ports;before=list(p.wire.state['reads'])
    with pytest.raises(PermissionError):p.invoke(port,owner='foreign@example.invalid',signed_owner=OWNER)
    assert p.wire.state['reads']==before and p.queries==[]and p.writes==[]


@pytest.mark.parametrize('port,purpose',PORTS)
def test_public_port_rechecks_current_native_membership_before_effect(public_ports,port,purpose):
    p=public_ports;p.wire.state['member']=False
    with pytest.raises(PermissionError):p.invoke(port)
    assert p.queries==[]and p.writes==[]


@pytest.mark.parametrize('port,purpose',PORTS)
def test_public_port_rejects_fresh_signed_foreign_owner_without_an_owned_bot(public_ports,port,purpose):
    p=public_ports
    with pytest.raises(PermissionError):p.invoke(port,owner='foreign@example.invalid')
    assert p.queries==[]and p.writes==[]


def test_save_browser_library_selection_rejects_wrong_purpose_and_invalid_selection(public_ports):
    p=public_ports
    with pytest.raises(PermissionError):p.invoke('save_browser_library_selection',courses=[COURSE],purpose='native-read')
    with pytest.raises(ValueError):p.invoke('save_browser_library_selection',courses=[{**COURSE,'course_ref':'untrusted'}])
    assert p.saved=={}and p.writes==[]


def test_native_browser_pdf_attachments_rejects_changed_file_ownership(public_ports):
    p=public_ports;file=add_pdf(p);file.owner='foreign@example.invalid'
    with pytest.raises(PermissionError):p.invoke('native_browser_pdf_attachments')
    assert p.writes==[]


def test_native_browser_pending_handoffs_rejects_invalid_cursor_before_pending_query(public_ports):
    p=public_ports
    with pytest.raises(ValueError):p.invoke('native_browser_pending_handoffs',cursor=' invalid ')
    assert p.queries==[]


def test_native_browser_library_preference_rejects_corrupted_snapshot(public_ports):
    p=public_ports;p.saved[CHANNEL]='{"courses":"untrusted"}'
    with pytest.raises(ValueError):p.invoke('native_browser_library_preference')
    assert p.writes==[]
