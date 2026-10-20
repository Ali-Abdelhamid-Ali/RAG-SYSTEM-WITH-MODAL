"""Real API clients and bridge handlers share signed wire bytes, without a bench.

Only native ORM state, the native lesson authority, and durable nonce storage
are doubles. Serialization, RFC 9421 verification, reply identity/idempotency,
source revision/digest checks, and delivery LMS provenance validation are real.
"""
import asyncio
import base64
from hashlib import sha256
import importlib
import json
from pathlib import Path
import re
import sys
import types
from datetime import datetime

import httpx
import pytest
from pydantic import ValidationError

from scr.integrations.frappe_native_reader import RavenDeliverySettings
from scr.integrations.api_contracts import MessageFeedbackPayload
from scr.integrations.library_access import (
    LibraryIdentityDenied, RavenLibraryIdentityClient, RavenLibraryIdentitySettings,
)
from scr.integrations.raven_job_contract import (
    RavenBridgeDeliveryClient, RavenDeliveryCallback, RavenDeliveryStaleSource,
    RavenDeliveryTerminal, deterministic_job_id, deterministic_reply_id,
)
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose

OWNER='student@example.invalid'
SITE='university.invalid'
AUTHORITY='bridge.example.invalid'
CHANNEL='thread-a'
QUESTION='question-a'
COURSE='anatomy'
LESSON='lesson-1'
CALLBACK=f'https://{AUTHORITY}/api/method/raven_chat_bridge.events.deliver_job_result'
IDENTITY=f'https://{AUTHORITY}/api/method/raven_chat_bridge.native_reader.library_identity'


@pytest.fixture
def wire_bridge(monkeypatch,tmp_path):
    for name in tuple(sys.modules):
        if name=='raven_chat_bridge' or name.startswith('raven_chat_bridge.'):
            monkeypatch.delitem(sys.modules,name,raising=False)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4]/'bridge'))
    f=types.ModuleType('frappe')
    f.PermissionError=PermissionError;f.ValidationError=ValueError;f.DuplicateEntryError=type('DuplicateEntryError',(Exception,),{})
    f.whitelist=lambda **kw:lambda fn:fn
    f.local=types.SimpleNamespace(site=SITE,response={});f.session=types.SimpleNamespace(user='Guest')
    f.conf={'raven_chat_bridge_enabled':True,'raven_chat_bridge_student_roles':['LMS Student'],
            'raven_service_auth_mode':'signed','raven_service_auth_environment':'isolated',
            'raven_service_auth_api_authority':'api.example.invalid','raven_service_auth_bridge_authority':AUTHORITY,
            'raven_service_auth_replay_redis_url':'redis://unused.invalid/0',
            'raven_service_auth_allow_insecure_same_host_http':False}
    keys=[]
    for purpose in ('jobs','library','result-write','native-read','stream-relay'):
        path=tmp_path/f'{purpose}.json'
        path.write_text(json.dumps([{'key_id':purpose+'-key','purpose':purpose,'site':SITE,
                                    'secret':base64.b64encode(b'x'*32).decode(),'status':'active','not_after':None}]))
        path.chmod(0o600)
        config={'jobs':'outbound','library':'library','result-write':'result','native-read':'read','stream-relay':'stream'}[purpose]
        f.conf[f'raven_service_auth_{config}_keyring_file']=str(path)
        keys.append(ServiceKey(key_id=purpose+'-key',purpose=ServicePurpose(purpose),site=SITE,secret=b'x'*32))
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority=AUTHORITY,keys=tuple(keys),
                             replay_redis_url='redis://unused.invalid/0')
    question='What does the heart do?'
    messages={QUESTION:{'name':QUESTION,'channel_id':'parent-a','owner':OWNER,'is_bot_message':0,'text':question,
                        'rag_chat_question_digest':sha256(question.encode()).hexdigest(),'rag_chat_source_revision':2}}
    bot=types.SimpleNamespace(name='bot-a',student_user=OWNER,raven_user='bot-user-a',model_provider='Local LLM',is_ai_bot=True)
    channels={CHANNEL:types.SimpleNamespace(name=CHANNEL,is_thread=True,is_ai_thread=True,is_dm_thread=True,thread_bot=bot.name,channel_name=QUESTION),
              'parent-a':types.SimpleNamespace(name='parent-a',is_thread=False,is_direct_message=True,dm_user_1='student-raven-a',dm_user_2=bot.raven_user)}
    state={'enabled':1,'member':True,'lesson_allowed':True,'inserts':0,'reads':[],'provenance':[],'requests':[]}
    def get_all(doctype,**kw):
        state['reads'].append(doctype)
        if doctype=='Has Role':return ['LMS Student']
        if doctype=='Student':return ['student-record']
        if doctype=='Program Enrollment':return []
        if doctype=='LMS Enrollment':return [COURSE]
        if doctype=='LMS Course':return [{'name':COURSE,'published':1,'upcoming':0}]
        raise AssertionError((doctype,kw))
    class DB:
        def exists(self,doctype,filters):
            if doctype=='Student':return filters=={'user':OWNER}
            if doctype=='DocType':return True
            if doctype=='Raven Channel Member':return state['member'] and filters['user_id']=='student-raven-a' and filters['channel_id']in channels
            raise AssertionError((doctype,filters))
        def get_value(self,doctype,name,fields,**kw):
            state['reads'].append(doctype)
            if doctype=='User':return state['enabled'] if fields=='enabled' else 'Website User'
            if doctype=='Raven Bot':return bot.name if name=={'student_user':OWNER} else None
            if doctype=='Raven User':
                return {'type':'Bot','bot':bot.name,'enabled':1} if kw.get('as_dict') else 'student-raven-a'
            if doctype=='Raven Message':
                row=messages.get(name)
                if row is None:return None
                if isinstance(fields,str):return row.get(fields)
                values={field:row.get(field)for field in fields}
                return values if kw.get('as_dict') else tuple(values.values())
            raise AssertionError((doctype,name,fields))
        def set_value(self,doctype,name,values,**kw):
            assert doctype=='Raven Message';messages[name].update(values)
    f.db=DB();f.db.get_all=get_all;f.get_all=get_all
    def get_doc(doctype,name=None):
        if isinstance(doctype,dict):
            class NewMessage:
                def insert(self,**kw):
                    assert kw=={'ignore_permissions':True,'set_name':doctype['name']}
                    assert doctype['name']not in messages
                    messages[doctype['name']]=dict(doctype);state['inserts']+=1
            return NewMessage()
        if doctype=='Raven Bot':assert name==bot.name;return bot
        if doctype=='Raven Channel':return channels[name]
        if doctype=='Raven Message':return types.SimpleNamespace(**messages[name])
        raise AssertionError((doctype,name))
    f.get_doc=get_doc;f.has_permission=lambda *a,**kw:state['member']
    f.get_installed_apps=lambda:[]
    f.utils=types.SimpleNamespace(strip_html_tags=lambda value:re.sub('<[^>]*>','',value))
    monkeypatch.setitem(sys.modules,'frappe',f)
    e=importlib.import_module('raven_chat_bridge.events')
    reader=importlib.import_module('raven_chat_bridge.native_reader')
    access=importlib.import_module('raven_chat_bridge.lms_access')
    def native_authority(owner,course,lessons):
        state['provenance'].append((owner,course,tuple(lessons)))
        return list(lessons) if state['lesson_allowed'] and owner==OWNER and course==COURSE else []
    monkeypatch.setattr(access,'allowed_lms_lessons',native_authority)
    adapter=importlib.import_module('raven_chat_bridge.service_auth');core=adapter._core()
    class Replay:
        seen=set()
        async def consume(self,*,key,ttl_seconds):
            if key in self.seen:return False
            self.seen.add(key);return True
        async def close(self):pass
    replay=Replay()
    monkeypatch.setattr(core.RedisReplayStore,'from_url',classmethod(lambda cls,url:replay))
    def handle(request):
        state['requests'].append(request)
        body=request.content
        f.request=types.SimpleNamespace(method='POST',is_secure=True,path=request.url.path,query_string=b'',
                                        headers=request.headers,get_data=lambda **kw:body)
        f.local.response={}
        try:
            handler=e.deliver_job_result if request.url.path.endswith('deliver_job_result') else reader.library_identity
            result=handler(**json.loads(body))
            return httpx.Response(200,json={'message':result})
        except PermissionError:
            return httpx.Response(403,json={'error':'denied'})
        except ValueError:
            return httpx.Response(f.local.response.get('http_status_code',422),json={'error':'invalid'})
    return types.SimpleNamespace(frappe=f,events=e,reader=reader,auth=auth,state=state,messages=messages,handle=handle)


def callback_payload():
    return RavenDeliveryCallback(job_id=deterministic_job_id(SITE,CHANNEL,QUESTION,2),owner_user_id=OWNER,
        channel_id=CHANNEL,question_message_id=QUESTION,source_revision=2,
        reply_message_id=deterministic_reply_id(SITE,CHANNEL,QUESTION,2),
        question_digest=sha256(b'What does the heart do?').hexdigest(),reply='  يضخ الدم <safely>\n',
        lms_access_contract='lms-access-v1',lms_source_lessons=[{'course':COURSE,'lessons':[LESSON]}])


@pytest.mark.parametrize('stale',['text','revision'])
def test_actual_delivery_client_serialization_reaches_bridge_revision_provenance_and_repeat_guards(wire_bridge,stale):
    w=wire_bridge;payload=callback_payload()
    async def handler(request):return await asyncio.to_thread(w.handle,request)
    async def deliver():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client=RavenBridgeDeliveryClient(RavenDeliverySettings(CALLBACK,''),client=http,service_auth_settings=w.auth,site=SITE)
            return await client.deliver(payload)
    first=asyncio.run(deliver());second=asyncio.run(deliver())
    assert first==second and first.raven_reply_message_id==str(payload.reply_message_id)
    assert w.state['inserts']==1
    assert w.state['provenance']==[(OWNER,COURSE,(LESSON,))]*2
    raw=json.loads(w.state['requests'][0].content)
    assert raw==payload.model_dump(mode='json')
    assert raw['lms_source_lessons']==[{'course':COURSE,'lessons':[LESSON]}]
    assert w.messages[str(payload.reply_message_id)]['text']=='<p>  يضخ الدم &lt;safely&gt;<br></p>'
    # Same signed wire request replays fail even though fresh-signed retries work.
    assert w.handle(w.state['requests'][0]).status_code==403
    if stale=='text':w.messages[QUESTION]['text']='Edited question'
    else:w.messages[QUESTION]['rag_chat_source_revision']=3
    with pytest.raises(RavenDeliveryStaleSource):asyncio.run(deliver())
    assert w.state['inserts']==1 and len(w.state['provenance'])==2


def test_actual_delivery_rechecks_native_lesson_access_before_repeat_write(wire_bridge):
    w=wire_bridge
    async def handler(request):return await asyncio.to_thread(w.handle,request)
    async def deliver():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client=RavenBridgeDeliveryClient(RavenDeliverySettings(CALLBACK,''),client=http,service_auth_settings=w.auth,site=SITE)
            return await client.deliver(callback_payload())
    asyncio.run(deliver())
    w.state['lesson_allowed']=False
    with pytest.raises(RavenDeliveryTerminal):asyncio.run(deliver())
    assert w.state['inserts']==1 and w.state['provenance']==[(OWNER,COURSE,(LESSON,))]*2


def test_actual_signed_identity_client_body_is_accepted_by_actual_bridge_identity_and_replay_denied(wire_bridge):
    w=wire_bridge
    settings=RavenLibraryIdentitySettings(identity_url=IDENTITY,site=SITE,service_auth_settings=w.auth,cache_seconds=0)
    with httpx.Client(transport=httpx.MockTransport(w.handle)) as http:
        client=RavenLibraryIdentityClient(settings,client=http)
        evidence=client.fetch_fresh(OWNER)
        assert evidence.owner_user_id==OWNER and evidence.lms_course_ids==frozenset({COURSE})
        request=w.state['requests'][0]
        assert json.loads(request.content)=={'owner_user_id':OWNER,'lms_access_contract':'lms-access-v1'}
        assert w.handle(request).status_code==403
        w.state['enabled']=0
        with pytest.raises(LibraryIdentityDenied):client.fetch_fresh(OWNER)
    assert w.frappe.session.user=='Guest'


@pytest.mark.parametrize('answer',['x'*12000,'ع'*6000])
def test_feedback_suggested_answer_byte_limit_matches_backend_before_durable_intent(wire_bridge,answer):
    w=wire_bridge;reply_id=str(callback_payload().reply_message_id)
    w.messages[reply_id]={'name':reply_id,'channel_id':CHANNEL,'bot':'bot-user-a','is_bot_message':1,
                          'message_batch_id':reply_id,'text':'<p>answer</p>'}
    w.frappe.session.user=OWNER
    w.frappe.utils.now_datetime=lambda:datetime(2026,10,20,12)
    enqueued=[];writes=[]
    w.frappe.enqueue=lambda *a,**kw:enqueued.append((a,kw))
    original=w.frappe.db.set_value
    def record(*args,**kwargs):writes.append((args,kwargs));return original(*args,**kwargs)
    w.frappe.db.set_value=record
    backend=MessageFeedbackPayload(feedback='dislike',suggested_answer=answer,native_source_revision=1)
    assert len(backend.suggested_answer.encode('utf-8'))==12000
    assert w.events.set_message_feedback(CHANNEL,reply_id,'dislike',suggested_answer=answer)=={'status':'queued'}
    assert w.messages[reply_id]['rag_feedback_suggested_answer']==answer
    assert w.messages[reply_id]['rag_feedback_revision']==1 and len(enqueued)==len(writes)==1
    invalid='ع'*6001
    with pytest.raises(ValidationError):MessageFeedbackPayload(feedback='dislike',suggested_answer=invalid,native_source_revision=2)
    with pytest.raises(ValueError,match='suggested answer'):w.events.set_message_feedback(CHANNEL,reply_id,'dislike',suggested_answer=invalid)
    assert len(writes)==len(enqueued)==1 and w.messages[reply_id]['rag_feedback_revision']==1
