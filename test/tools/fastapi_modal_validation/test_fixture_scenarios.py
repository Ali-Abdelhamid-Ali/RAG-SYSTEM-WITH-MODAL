"""Actual signed ASGI/native schemas; synthetic replay port, no external egress."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch
import httpx
import pytest
from tools.fastapi_modal_validation import bridge_fixture as b, validate as v
from tools.fastapi_modal_validation.fixture_scenarios import *
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose,sign_service_request


@pytest.fixture
def scenario(tmp_path):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-transitions');f=v.fixture_read(bundle/'fixture.json')
    class Replay:
        def __init__(self):self.seen=set()
        async def consume(self,*,key,ttl_seconds):
            if key in self.seen:return False
            self.seen.add(key);return True
        async def close(self):pass
    replay=Replay()
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='raven.localhost',keys=(ServiceKey('synthetic-native',ServicePurpose.NATIVE_READ,'raven.localhost',b'n'*32),ServiceKey('synthetic-control',ServicePurpose.LIBRARY_ADMIN,'raven.localhost',b'c'*32),ServiceKey('synthetic-other-admin',ServicePurpose.LIBRARY_ADMIN,'raven.localhost',b'd'*32)),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    env={'VALIDATION_FIXTURE_PATH':str(bundle/'fixture.json'),'VALIDATION_CALLBACK_DB':str(bundle/'callbacks.sqlite'),
         'VALIDATION_FIXTURE_CONTROL_ENABLED':'true','VALIDATION_PROJECT':PROJECT,'VALIDATION_FIXTURE_CONTROL_KEY_ID':'synthetic-control'}
    from raven_service_auth.service_auth import RedisReplayStore
    with patch.dict(os.environ,env),patch.object(ServiceAuthSettings,'from_environment',return_value=auth),patch.object(RedisReplayStore,'from_url',return_value=replay):
        yield b.create_app(),auth,f,bundle


def signed(auth,path,payload,*,owner=None,purpose=None,key_id=None):
    purpose=purpose or (ServicePurpose.LIBRARY_ADMIN if path==CONTROL_PATH else ServicePurpose.NATIVE_READ)
    key_id=key_id or ('synthetic-control' if purpose is ServicePurpose.LIBRARY_ADMIN else 'synthetic-native')
    raw=json.dumps(payload,separators=(',',':')).encode()
    headers=sign_service_request(settings=auth,purpose=purpose,key_id=key_id,site='raven.localhost',method='POST',transport_url='http://bridge-fixture:8080'+path,body=raw,owner_user_id=owner or payload['owner_user_id'],effective_authority='raven.localhost',channel_id=None)
    return raw,headers


def test_signed_transitions_real_contracts_content_and_restart(scenario):
    app,auth,f,bundle=scenario
    from scr.integrations.lms_contract import LmsCatalogPage,LmsLessonContent
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://bridge-fixture:8080') as c:
            async def call(path,payload):
                raw,headers=signed(auth,path,payload);return await c.post(path,content=raw,headers=headers)
            async def native(method,**kw):
                r=await call('/api/method/raven_chat_bridge.lms_read.'+method,dict(owner_user_id=b.SYNC_OWNER,**kw));assert r.status_code==200
                return r.json()['message']
            original=await native('lms_lesson_content',lesson=f['lesson']);assert original==b.lesson(f,19444)
            baseline=await native('lms_catalog');assert baseline==b.catalog(f)
            stable_digest=None
            for revision,phase in enumerate(PHASES[1:]):
                r=await call(CONTROL_PATH,dict(owner_user_id=CONTROL_OWNER,expected_revision=revision,phase=phase));assert r.status_code==200
                assert r.json()['revision']==revision+1
                assert ScenarioState(str(bundle/'callbacks.sqlite')).read()==r.json()
                page=LmsCatalogPage.model_validate(await native('lms_catalog'))
                base=LmsLessonContent.model_validate(await native('lms_lesson_content',lesson=f['lesson']))
                if stable_digest is None:stable_digest=base.attachments[0].digest
                assert stable_digest==base.attachments[0].digest # changed/deleted target never changes base again
                if phase in ('new_ids','changed','deleted'):
                    assert NEW_LESSON in [x.name for x in page.items]
                    added=LmsLessonContent.model_validate(await native('lms_lesson_content',lesson=NEW_LESSON))
                    if phase=='deleted':assert not added.attachments
                    else:
                        attachment=added.attachments[0];expected=synthetic_pdf(int(phase=='changed'))
                        assert attachment.digest==hashlib.sha256(expected).hexdigest()
                        raw,headers=signed(auth,'/api/method/raven_chat_bridge.lms_read.lms_file',dict(owner_user_id=b.SYNC_OWNER,file=NEW_FILE,offset=0,length=len(expected)))
                        file=await c.post('/api/method/raven_chat_bridge.lms_read.lms_file',content=raw,headers=headers)
                        assert file.content==expected
                if phase in ('unpublished','revoked'):assert NEW_LESSON not in [x.name for x in page.items]
                if phase in ('deleted','unpublished','revoked'):
                    path='/api/method/raven_chat_bridge.lms_read.lms_file';raw,headers=signed(auth,path,dict(owner_user_id=b.SYNC_OWNER,file=NEW_FILE,offset=0,length=100))
                    assert (await c.post(path,content=raw,headers=headers)).status_code==404
            r=await call('/api/method/raven_chat_bridge.native_reader.library_identity',{'owner_user_id':f['owner_user_id']})
            assert r.json()['message']['lms_course_ids']==[]
            assert r.json()['message']['enabled'] is True # private assistant still possible, not course access
    asyncio.run(run())


def test_control_auth_replay_cas_foreign_and_skip_denied(scenario):
    app,auth,f,bundle=scenario
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://bridge-fixture:8080') as c:
            payload=dict(owner_user_id=CONTROL_OWNER,expected_revision=0,phase='multichunk')
            raw,headers=signed(auth,CONTROL_PATH,payload)
            assert (await c.post(CONTROL_PATH,content=raw)).status_code==401
            data,hs=signed(auth,CONTROL_PATH,payload,key_id='synthetic-other-admin')
            assert (await c.post(CONTROL_PATH,content=data,headers=hs)).status_code==403
            data,hs=signed(auth,CONTROL_PATH,payload,purpose=ServicePurpose.NATIVE_READ)
            assert (await c.post(CONTROL_PATH,content=data,headers=hs)).status_code==401
            assert (await c.post(CONTROL_PATH,content=raw+b' ',headers=headers)).status_code==401
            for owner in (f['owner_user_id'],b.SYNC_OWNER,'foreign@invalid'):
                data,hs=signed(auth,CONTROL_PATH,dict(payload,owner_user_id=owner))
                assert (await c.post(CONTROL_PATH,content=data,headers=hs)).status_code==403
            data,hs=signed(auth,CONTROL_PATH,dict(payload,phase='changed'))
            assert (await c.post(CONTROL_PATH,content=data,headers=hs)).status_code==409
            # Tamper attempt did not advance state; fresh signature works once.
            raw,headers=signed(auth,CONTROL_PATH,payload)
            assert (await c.post(CONTROL_PATH,content=raw,headers=headers)).status_code==200
            assert (await c.post(CONTROL_PATH,content=raw,headers=headers)).status_code==401
            raw,headers=signed(auth,CONTROL_PATH,payload)
            assert (await c.post(CONTROL_PATH,content=raw,headers=headers)).status_code==409
            assert ScenarioState(str(bundle/'callbacks.sqlite')).read()['revision']==1
    asyncio.run(run())


def test_nonmedical_pdf_real_parser_pages_and_distinct_text():
    import io
    from pypdf import PdfReader
    one=synthetic_pdf(0);two=synthetic_pdf(1)
    assert one==synthetic_pdf(0) and one!=two and len(one)<262144
    pages=PdfReader(io.BytesIO(one)).pages;assert len(pages)==3
    for page,topic in zip(pages,('ORBITAL GARDEN','COPPER LIBRARY','VIOLET HARBOR')):
        text=page.extract_text();assert topic in text and 'SYNTHETIC ONLY' in text and len(text)>2500


def test_control_disabled_by_default_and_wrong_project_refused(scenario,monkeypatch):
    _,_,_,_=scenario
    monkeypatch.delenv('VALIDATION_FIXTURE_CONTROL_ENABLED')
    app=b.create_app()
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://bridge-fixture:8080') as c:
            assert (await c.post(CONTROL_PATH,json={})).status_code==404
    asyncio.run(run())
    monkeypatch.setenv('VALIDATION_FIXTURE_CONTROL_ENABLED','true');monkeypatch.setenv('VALIDATION_PROJECT','other-project')
    with pytest.raises(ValueError):b.create_app()


def test_multi_chunk_attachment_does_not_replace_original_numeric_pdf(scenario):
    _,_,f,bundle=scenario
    raw=(bundle/f['pdf']['path']).read_bytes()
    page,lessons,files=view(f,raw,{'phase':'multichunk'},b.catalog,b.lesson)
    assert files[BASE_FILE]==raw
    assert lessons[f['lesson']]['attachments'][0]==b.lesson(f,len(raw))['attachments'][0]
    assert lessons[f['lesson']]['attachments'][1]['file']==MULTICHUNK_FILE
    assert files[MULTICHUNK_FILE]==synthetic_pdf(0)
    assert len(files)==2


def test_state_rejects_invalid_types_and_stale_revision_without_changes(tmp_path):
    state=ScenarioState(str(tmp_path/'state.sqlite'))
    for revision,phase in [(True,'multichunk'),(0,'changed'),(-1,'multichunk'),(0,'foreign')]:
        with pytest.raises(ValueError):state.advance(revision,phase)
        assert state.read()['revision']==0
    state.advance(0,'multichunk')
    other=ScenarioState(str(tmp_path/'state.sqlite'))
    with pytest.raises(ValueError):other.advance(0,'multichunk')
    assert other.read()==state.read()


@pytest.mark.parametrize('key_id',['','synthetic-native','missing-key'])
def test_control_key_binding_required_before_exposing_control(scenario,monkeypatch,key_id):
    monkeypatch.setenv('VALIDATION_FIXTURE_CONTROL_KEY_ID',key_id)
    with pytest.raises(Exception):b.create_app()
