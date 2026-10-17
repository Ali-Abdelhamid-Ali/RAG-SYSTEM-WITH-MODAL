"""Source/unit proof only, not live Frappe or authenticated Socket.IO acceptance."""
import ast
import importlib
import os
import subprocess
from pathlib import Path
import sys
from types import ModuleType,SimpleNamespace as NS
import pytest

BASE=Path(__file__).resolve().parents[1]
@pytest.fixture
def policy(monkeypatch):
    for name in list(sys.modules):
        if name=='raven_chat_bridge' or name.startswith('raven_chat_bridge.'):
            monkeypatch.delitem(sys.modules,name,raising=False)
    monkeypatch.syspath_prepend(str(BASE))
    frappe=ModuleType('frappe');frappe.conf={};frappe.PermissionError=PermissionError;frappe.ValidationError=ValueError
    monkeypatch.setitem(sys.modules,'frappe',frappe)
    return importlib.import_module('raven_chat_bridge.browser_handoff'),frappe

def test_mode_explicit_and_fail_closed(policy):
    module,frappe=policy
    assert module.browser_dispatch_enabled() is False
    for value in (True,None,'Browser',1,[],{}):
        frappe.conf['raven_chat_bridge_dispatch_mode']=value
        with pytest.raises(ValueError):module.browser_dispatch_enabled()
    frappe.conf['raven_chat_bridge_dispatch_mode']='browser'
    for value in (None,False,'true',1):
        frappe.conf['raven_chat_bridge_browser_auth_enabled']=value
        with pytest.raises(ValueError):module.browser_dispatch_enabled()
    frappe.conf['raven_chat_bridge_browser_auth_enabled']=True
    assert module.browser_dispatch_enabled() is True

def test_owner_targeted_after_commit_ids_only(policy):
    module,frappe=policy;calls=[]
    frappe.publish_realtime=lambda *args,**kw:calls.append((args,kw))
    module.announce_pending(user='owner-a',channel_id='own-thread',question_id='source-a',source_revision=2)
    assert calls==[(('raven_assistant_handoff',{'channel_id':'own-thread','question_message_id':'source-a','source_revision':2}),{'user':'owner-a','after_commit':True})]

def test_actual_worker_and_reconcile_do_not_read_or_send_in_browser_mode(policy):
    module,frappe=policy
    frappe.conf.update(raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True)
    tree=ast.parse((BASE/'raven_chat_bridge/events.py').read_text())
    # Execute the actual entrypoints; any accidental progression beyond the mode
    # guard fails because no content, DB, HTTP, or enqueue dependencies exist.
    names={'call_chat_service','reconcile_pending_handoffs','_enqueue_handoff'}
    functions=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    ns={'__name__':'raven_chat_bridge.events','__package__':'raven_chat_bridge','_feature_enabled':lambda:True,
        'pilot_scope':NS(require_channel=lambda *a:None),'frappe':frappe,
        'browser_dispatch_enabled':module.browser_dispatch_enabled,'announce_pending':module.announce_pending}
    exec(compile(ast.Module(body=functions,type_ignores=[]),'<actual-events-entrypoints>','exec'),ns)
    ns['call_chat_service'](channel_id='own-thread',user='owner-a',question_id='source-a',question='never read')
    ns['reconcile_pending_handoffs']()
    calls=[];frappe.publish_realtime=lambda *a,**kw:calls.append((a,kw))
    ns['_enqueue_handoff'](channel_id='own-thread',user='owner-a',question_id='source-a',question='not in event',source_revision=1)
    assert len(calls)==1 and 'question' not in calls[0][0][1]

@pytest.fixture
def ports(policy,monkeypatch):
    mode,frappe=policy;frappe.conf.update(raven_chat_bridge_dispatch_mode='browser',raven_chat_bridge_browser_auth_enabled=True)
    events=ModuleType('raven_chat_bridge.events');calls=[]
    events._require_callback_request=lambda **kw:calls.append(('signature',kw))
    events._authorized_thread_bot=lambda owner,channel:NS(name='own-bot')
    events._student_and_bot=lambda owner:('student-raven-id',NS(name='own-bot'))
    events._has_current_channel_access=lambda owner,student,channel:True
    events._valid_source_revision=lambda v:v if type(v)is int and v>0 else (_ for _ in ()).throw(ValueError())
    events._text=lambda source:source.text
    events._authorized_request=lambda *args:NS(name='own-bot')
    events._source_revision_is_current=lambda *a:True
    events._batch_image_attachment_id=lambda *a,**kw:'native-image'
    events._job_identifier=lambda *args:'deterministic-job'
    events._mark_accepted=lambda *a,**kw:calls.append(('cas',a,kw))
    selection=ModuleType('raven_chat_bridge.library_selection')
    selection.source_library_selection=lambda source:{'course_ref':'saved-course'}
    selection.bind_library_course_after_acceptance=lambda *a:calls.append(('bind',a))
    provisioning=ModuleType('raven_chat_bridge.provisioning')
    for name in ('HANDOFF_CHANNEL_FIELD','HANDOFF_SOURCE_REVISION_FIELD','HANDOFF_STATE_FIELD'):setattr(provisioning,name,name)
    auth=ModuleType('raven_chat_bridge.service_auth');auth.service_purpose=lambda p:p
    for name,value in [('events',events),('library_selection',selection),('provisioning',provisioning),('service_auth',auth)]:monkeypatch.setitem(sys.modules,'raven_chat_bridge.'+name,value)
    return importlib.import_module('raven_chat_bridge.browser_submit'),frappe,events,calls

def test_invalid_signature_precedes_mode_and_all_source_reads(ports):
    module,frappe,events,calls=ports
    events._require_callback_request=lambda **kw:(_ for _ in ()).throw(PermissionError())
    frappe.conf={}
    with pytest.raises(PermissionError):module.submit_envelope(owner_user_id='a',channel_id='t',question_message_id='m',source_revision=1)
    assert calls==[]

def test_foreign_source_metadata_denied_before_content(ports):
    module,frappe,events,calls=ports
    frappe.db=NS(get_value=lambda *a,**kw:NS(owner='foreign',get=lambda k:{'HANDOFF_CHANNEL_FIELD':'t','HANDOFF_SOURCE_REVISION_FIELD':1}[k]))
    frappe.get_doc=lambda *a:pytest.fail('foreign text read')
    with pytest.raises(PermissionError):module.submit_envelope(owner_user_id='a',channel_id='t',question_message_id='m',source_revision=1)

def test_envelope_saved_native_snapshot_and_ack_cas(ports):
    module,frappe,events,calls=ports
    frappe.db=NS(get_value=lambda *a,**kw:NS(owner='a',get=lambda k:{'HANDOFF_CHANNEL_FIELD':'t','HANDOFF_SOURCE_REVISION_FIELD':1}[k]))
    frappe.get_doc=lambda *a:NS(name='m',text='saved native question')
    value=module.submit_envelope(owner_user_id='a',channel_id='t',question_message_id='m',source_revision=1)
    assert value['question']=='saved native question' and value['library_selection']=={'course_ref':'saved-course'} and value['image_attachment_id']=='native-image'
    assert module.acknowledge_acceptance(owner_user_id='a',channel_id='t',question_message_id='m',source_revision=1,job_id='deterministic-job')=={'schema_version':1,'job_id':'deterministic-job'}
    assert any(c[0]=='cas' for c in calls)
    with pytest.raises(ValueError):module.acknowledge_acceptance(owner_user_id='a',channel_id='t',question_message_id='m',source_revision=1,job_id='forged-job')


@pytest.mark.parametrize('operation',['submit','pending','ack'])
def test_current_thread_acl_revocation_denies_before_content_or_mutation(ports,operation):
    module,frappe,events,calls=ports
    # The historical helper still succeeds: parent permission is insufficient.
    events._has_current_channel_access=lambda *args:False
    frappe.get_doc=lambda *args:pytest.fail('content read after thread revocation')
    frappe.get_all=lambda *args,**kw:pytest.fail('pending query after thread revocation')
    kwargs={'owner_user_id':'a','channel_id':'t','question_message_id':'m','source_revision':1}
    with pytest.raises(PermissionError):
        if operation=='pending':module.pending_handoffs(owner_user_id='a',channel_id='t')
        elif operation=='ack':module.acknowledge_acceptance(**kwargs,job_id='deterministic-job')
        else:module.submit_envelope(**kwargs)
    assert [c[0] for c in calls]==['signature']


@pytest.mark.parametrize('order',[
 ['api','events','browser_auth'],['events','api','browser_auth'],['browser_auth','api','events']])
def test_native_port_import_orders_do_not_read_configuration_or_call_ports(order,tmp_path):
 code=r'''
import sys,types,socket,importlib
sys.path.insert(0,sys.argv[1]);sys.path.insert(0,sys.argv[2])
def denied(*args,**kwargs):raise AssertionError('import attempted external work')
socket.socket.connect=denied;socket.socket.connect_ex=denied;socket.getaddrinfo=denied
class NoRequestIO:
 def __getattr__(self,name):raise AssertionError('import attempted request/config/DB access')
 def get(self,*a,**k):raise AssertionError('import read configuration')
f=types.ModuleType('frappe');f.conf=NoRequestIO();f.db=NoRequestIO();f.local=NoRequestIO();f.session=NoRequestIO()
f.whitelist=lambda *a,**k:lambda fn:fn
f.PermissionError=PermissionError;f.ValidationError=ValueError
f.get_doc=denied;f.get_all=denied;f.get_meta=denied;f.enqueue=denied;f.publish_realtime=denied
sys.modules['frappe']=f
for name in sys.argv[3:]:
 module=importlib.import_module('raven_chat_bridge.'+name)
 assert module.__file__.startswith(sys.argv[1]+'/raven_chat_bridge/')
print('PURE_NATIVE_PORT_IMPORTS')
'''
 env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHON_DOTENV_DISABLED='1',PYTHONPYCACHEPREFIX=str(tmp_path/'fresh-pycache'))
 result=subprocess.run([sys.executable,'-B','-c',code,str(BASE),str(BASE/'vendor/raven_service_auth-0.1.2-py3-none-any.whl'),*order],env=env,capture_output=True,text=True,timeout=30)
 assert result.returncode==0,result.stderr
 assert result.stdout.strip()=='PURE_NATIVE_PORT_IMPORTS'
