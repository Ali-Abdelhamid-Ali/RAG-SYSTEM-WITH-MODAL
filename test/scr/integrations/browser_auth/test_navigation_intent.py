"""Server-owned completion after fresh context, not an open redirect or channel claim."""
import asyncio
from types import SimpleNamespace as N
from urllib.parse import urlencode
import httpx
import pytest
from sqlalchemy import select
from scr.DB.models.browser_session import BrowserAuthTransaction,BrowserAuthFamily
from scr.integrations.browser_auth.context import BrowserContext
from scr.integrations.browser_auth.runtime import BrowserRuntime
from scr.integrations.browser_auth.http import create_browser_auth_app
from scr.stores.browser_sessions.contracts import BrowserIdentity,BrowserDenied
from test.scr.stores.browser_sessions.test_repository import auth

class Provider:
    state=None;revoked=0;exchanges=0
    def authorize_url(self,state,challenge):self.state=state;self.challenge=challenge;return 'https://campus.invalid/native-authorize?'+urlencode({'state':state})
    async def exchange(self,code,verifier):self.exchanges+=1;return {'access_token':'synthetic-ephemeral'}
    def credentials(self,value):return value
    async def identity(self,value):return BrowserIdentity('https://campus.invalid','native-sub','student-a')
    async def revoke(self,value):self.revoked+=1
class Reader:
    calls=0
    async def live(self,identity):
        assert identity.owner_user_id=='student-a';self.calls+=1
        return BrowserContext('own-parent',('current-thread',))

def runtime(auth):
    repo,_,_=auth;provider=Provider();reader=Reader();settings=N(public_origin='https://campus.invalid',internal_authority='campus.invalid')
    r=BrowserRuntime(settings,repo,provider,reader,None)
    return create_browser_auth_app(settings,lambda:r),r

@pytest.mark.parametrize('intent,expected',[('current-thread','/thread/current-thread'),('foreign-thread',''),(None,'')])
def test_callback_uses_only_current_native_thread_and_one_shot_loop_marker(auth,intent,expected):
    app,r=runtime(auth);repo,factory,_=auth
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://campus.invalid') as client:
            start=await client.get('/auth/start',params={} if intent is None else {'thread':intent});assert start.status_code==303
            with factory() as s:
                row=s.scalar(select(BrowserAuthTransaction));assert intent is None or intent.encode() not in row.sealed_verifier
            response=await client.get('/auth/callback',params={'state':r.provider.state,'code':'native-code'})
            assert response.status_code==303
            assert response.headers['location']=='https://campus.invalid/raven/dm-channel/own-parent'+expected+'#raven-assistant-auth-return'
            assert r.context_reader.calls==1 and r.provider.revoked==1 and r.provider.exchanges==1
            replay=await client.get('/auth/callback',params={'state':r.provider.state,'code':'native-code'})
            assert replay.status_code==401 and r.provider.exchanges==1
            with factory() as s:assert len(s.scalars(select(BrowserAuthFamily)).all())==1
    asyncio.run(scenario())

@pytest.mark.parametrize('query',['owner_user_id=foreign','parent=foreign','return_url=https://foreign.invalid/','thread=a&thread=b','thread=https%3A%2F%2Fforeign.invalid%2F','thread='])
def test_invalid_navigation_query_denied_before_state_write(auth,query):
    app,r=runtime(auth);_,factory,_=auth
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://campus.invalid') as client:
            response=await client.get('/auth/start?'+query);assert response.status_code in (401,403)
        with factory() as s:assert s.scalar(select(BrowserAuthTransaction)) is None
        assert r.provider.exchanges==0 and r.context_reader.calls==0
    asyncio.run(scenario())

def test_claim_details_survive_repository_reconstruction_and_are_single_use(auth):
    repo,factory,_=auth;state,_=repo.new_transaction('current-thread')
    from scr.stores.browser_sessions.repository import BrowserSessionRepository
    second=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64,clock=repo.clock)
    claim=second.claim_transaction_details(state,state)
    assert claim.thread_channel=='current-thread' and len(claim.verifier)==43
    assert claim.verifier not in repr(claim)
    with pytest.raises(BrowserDenied):repo.claim_transaction_details(state,state)
