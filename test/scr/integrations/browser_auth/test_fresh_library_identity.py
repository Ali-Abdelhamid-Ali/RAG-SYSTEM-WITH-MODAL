"""Revocation proof with actual cached client and shared acceptance use case."""
import asyncio
from contextlib import nullcontext
from datetime import datetime,UTC
from functools import partial
from types import SimpleNamespace as NS
import httpx
import pytest
from fastapi import FastAPI,HTTPException
from scr.integrations.library_access import RavenLibraryIdentityClient,RavenLibraryIdentitySettings,IsolatedLibraryRuntime
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose
from scr.integrations.browser_auth.handoff import NativeBrowserHandoff
from scr.integrations.browser_auth.context import BrowserContext
from scr.integrations.raven_chat_service import accept_native_job
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.library.contracts import LibraryActor
from test.scr.integrations.test_raven_chat_service import _chat_settings, _install_test_admission


def test_fresh_identity_never_reuses_positive_ttl():
    calls=[]
    def native(request):
        calls.append(request)
        return httpx.Response(200,json={'message':{'lms_access_contract':'lms-access-v1','owner_user_id':'student-a','enabled':True,'has_student_record':True,'roles':['Student'],'program':None,'course_source_ids':[],'lms_course_ids':['selected','other'] if len(calls)==1 else ['other']}})
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api.localhost',keys=(ServiceKey(key_id='native',purpose=ServicePurpose.NATIVE_READ,site='raven.localhost',secret=b'x'*32),),replay_redis_url='redis://localhost:6379/9')
    settings=RavenLibraryIdentitySettings(identity_url='https://raven.invalid/api/method/raven_chat_bridge.events.library_identity',site='raven.localhost',service_auth_settings=auth,cache_seconds=30)
    with httpx.Client(transport=httpx.MockTransport(native)) as transport:
        client=RavenLibraryIdentityClient(settings,client=transport)
        assert client.fetch('student-a').lms_course_ids==frozenset({'selected','other'})
        assert client.fetch('student-a').lms_course_ids==frozenset({'selected','other'})
        assert len(calls)==1
        assert client.fetch_fresh('student-a').lms_course_ids==frozenset({'other'})
        assert len(calls)==2


def test_revoked_selected_course_with_other_live_course_never_creates_job_or_ack(monkeypatch,tmp_path,request):
    selected='course/'+'a'*64;other='course/'+'b'*64;calls=[];now=datetime(2026,10,16,tzinfo=UTC)
    class Identity:
        def resolve(self,**kwargs):pytest.fail('browser used cached actor')
        def resolve_fresh(self,*,owner_user_id):
            calls.append('fresh-course-grants')
            return LibraryActor(owner_user_id,frozenset(),frozenset({other}))
    source=VerifiedRavenSource(owner_user_id='student-a',assigned_bot_id='bot-a',site='raven.localhost',conversation_channel_id='thread',message_channel_id='thread',source_title=None,channel_created_at=now,channel_last_activity_at=now,last_activity_is_creation_fallback=False,message_id='source',content='question',message_created_at=now,role='user',source_key='a'*64,source_revision=1)
    class Lifecycle:
        def resolve_question(self,**kwargs):return source
        async def accept_verified_source(self,*args,**kwargs):pytest.fail('revoked course created job')
    app=FastAPI();app.state.raven_chat_settings=_chat_settings();app.state.raven_native_job_lifecycle=Lifecycle()
    _install_test_admission(app,monkeypatch,tmp_path,request)
    app.state.rag_library_runtime=IsolatedLibraryRuntime(lambda:nullcontext(object()),Identity(),None)
    class Port(NativeBrowserHandoff):
        def __init__(self):self.accept_job=partial(accept_native_job,fresh_library_identity=True)
        async def _call(self,method,payload,*,write=False):
            calls.append(method)
            assert not write,'revoked course acked'
            return {'schema_version':1,**payload,'question':'question','library_selection':{'course_ref':selected},'selection_cleared':False,'image_attachment_id':None}
    with pytest.raises(HTTPException) as error:
        asyncio.run(Port().submit(NS(owner_user_id='student-a'),BrowserContext('parent',('thread',)),'thread','source',1,NS(app=app)))
    assert error.value.status_code==403
    assert calls==['native_browser_submit_envelope','fresh-course-grants']
