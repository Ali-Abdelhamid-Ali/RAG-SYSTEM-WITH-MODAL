"""Fixed synthetic identity and durable callback scope, not Frappe/OAuth proof."""
import asyncio
import hashlib
import json
from uuid import uuid4
import httpx
from tools.fastapi_modal_validation import bridge_fixture as b
from tools.fastapi_modal_validation.fixture_scenarios import CONTROL_PATH,CONTROL_OWNER
from tools.fastapi_modal_validation.scenario_profiles import SECOND_OWNER,SECOND_CHANNEL,profile
from scr.shared.service_auth import ServiceKey,ServicePurpose
from scr.shared.lms_access import LMS_ACCESS_CONTRACT
from test.tools.fastapi_modal_validation.test_fixture_scenarios import scenario,signed


def test_real_signatures_valid_b_identity_and_native_source_cross_owner_denial(scenario):
    app,auth,f,bundle=scenario
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://bridge-fixture:8080') as c:
            async def call(method,payload,owner,channel=None):
                from scr.shared.service_auth import sign_service_request
                path='/api/method/'+method;raw=json.dumps(payload,separators=(',',':')).encode()
                hs=sign_service_request(settings=auth,purpose=ServicePurpose.NATIVE_READ,site=f['site'],method='POST',transport_url='http://bridge-fixture:8080'+path,body=raw,owner_user_id=owner,channel_id=channel,effective_authority='raven.localhost')
                return await c.post(path,content=raw,headers=hs)
            r=await call('raven_chat_bridge.native_reader.library_identity',{'owner_user_id':SECOND_OWNER},SECOND_OWNER)
            assert r.status_code==200
            identity=r.json()['message'];assert identity['enabled'] and identity['has_student_record']
            assert identity['roles']==['Student'] and identity['lms_course_ids']==[f['course']]
            second=profile(f,'baseline',private=True,second=True)
            payload=dict(owner_user_id=SECOND_OWNER,channel_id=SECOND_CHANNEL,message_id=second['question_message_id'],expected_role='user')
            r=await call('raven_chat_bridge.native_reader.resolve_native_source',payload,SECOND_OWNER,SECOND_CHANNEL)
            assert r.status_code==200 and r.json()['message']['assigned_bot_id']=='synthetic-second-assistant-bot-20261016'
            assert r.json()['message']['content']==second['question']
            first=profile(f,'baseline',private=True)
            payload['message_id']=first['question_message_id']
            assert (await call('raven_chat_bridge.native_reader.resolve_native_source',payload,SECOND_OWNER,SECOND_CHANNEL)).status_code==403
    asyncio.run(run())


def test_callback_restart_restores_exact_question_owner_channel_for_history(scenario):
    _,_,f,bundle=scenario
    second=profile(f,'baseline',private=True,second=True)
    callback={'job_id':str(uuid4()),'owner_user_id':SECOND_OWNER,'channel_id':SECOND_CHANNEL,
        'question_message_id':second['question_message_id'],'source_revision':0,'reply_message_id':str(uuid4()),
        'question_digest':hashlib.sha256(second['question'].encode()).hexdigest(),'reply':'SYNTHETIC PRIVATE AMBER symbol Z100.',
        'lms_access_contract':LMS_ACCESS_CONTRACT,'lms_source_lessons':[]}
    first=b.CallbackStore(str(bundle/'durable.sqlite'));first.accept(callback,second)
    restarted=b.CallbackStore(str(bundle/'durable.sqlite'))
    question=restarted.question_source_for_reply(f,callback['reply_message_id'])
    answer=restarted.assistant_source(f,callback['reply_message_id'])
    assert question['content']==second['question'] and question['message_id']==second['question_message_id']
    assert answer['owner_user_id']==question['owner_user_id']==SECOND_OWNER
    assert answer['message_channel_id']==question['message_channel_id']==SECOND_CHANNEL
    assert answer['assigned_bot_id']==question['assigned_bot_id']=='synthetic-second-assistant-bot-20261016'
    # Existing baseline callback records continue to resolve their original question.
    old=dict(callback,job_id=str(uuid4()),reply_message_id=str(uuid4()))
    first.accept(old)
    assert restarted.question_source_for_reply(f,old['reply_message_id'])==b.source(f)


def test_callback_metadata_scope_does_not_disclose_other_students_jobs(scenario):
    _,_,f,bundle=scenario
    store=b.CallbackStore(str(bundle/'scopes.sqlite'))
    ids=[]
    for second in (False,True):
        owner=profile(f,'baseline',private=True,second=second)
        payload={'job_id':str(uuid4()),'owner_user_id':owner['owner_user_id'],'channel_id':owner['channel'],
            'question_message_id':owner['question_message_id'],'reply_message_id':str(uuid4()),
            'question_digest':hashlib.sha256(owner['question'].encode()).hexdigest(),'reply':'SYNTHETIC only',
            'lms_access_contract':LMS_ACCESS_CONTRACT,'lms_source_lessons':[]}
        store.accept(payload,owner);ids.append(payload['job_id'])
    assert [r['job_id'] for r in store.state(SECOND_OWNER,f['owner_user_id'])]==[ids[1]]
    assert [r['job_id'] for r in store.state(f['owner_user_id'],f['owner_user_id'])]==[ids[0]]
