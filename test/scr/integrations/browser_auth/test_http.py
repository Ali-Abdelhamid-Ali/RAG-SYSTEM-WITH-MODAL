"""ASGI facade proof; provider/native reads are explicit doubles, not live Frappe."""
import asyncio
from types import SimpleNamespace
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from scr.DB.models.base import Base
from scr.DB.models.browser_session import BrowserAuthGate,BrowserAuthTransaction,BrowserAuthIdentity,BrowserAuthFamily,BrowserAuthRefresh,BrowserAuthAccess
from scr.stores.browser_sessions.repository import BrowserSessionRepository
from scr.stores.browser_sessions.contracts import BrowserIdentity,BrowserDenied
from scr.integrations.browser_auth.context import BrowserContext
from scr.integrations.browser_auth.runtime import BrowserRuntime
from scr.integrations.browser_auth.http import create_browser_auth_app,REFRESH_COOKIE

@pytest.fixture
def setup(tmp_path):
    engine=create_engine('sqlite:///'+str(tmp_path/'auth.sqlite'))
    Base.metadata.create_all(engine,tables=[c.__table__ for c in (BrowserAuthGate,BrowserAuthTransaction,BrowserAuthIdentity,BrowserAuthFamily,BrowserAuthRefresh,BrowserAuthAccess)])
    factory=sessionmaker(engine,expire_on_commit=False)
    with factory.begin() as s:s.add(BrowserAuthGate(id='login-start',window_start=0,count=0))
    repo=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64)
    settings=SimpleNamespace(internal_authority='campus.invalid',public_origin='https://campus.invalid')
    class Reader:
        calls=0;denied=False
        async def live(self,identity):
            self.calls+=1
            if self.denied:raise BrowserDenied('revoked')
            return BrowserContext('own-parent',('own-thread',))
    reader=Reader();runtime=BrowserRuntime(settings,repo,None,reader,None)
    refresh=repo.create_family(BrowserIdentity('https://campus.invalid','subject-a','student-a'))
    yield create_browser_auth_app(settings,lambda:runtime),runtime,reader,refresh
    engine.dispose()

def run(setup,callback):
    async def scenario():
        app,*_=setup
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://campus.invalid') as client:await callback(client)
    asyncio.run(scenario())

def test_cookie_session_mint_bearer_separation_and_logout(setup):
    app,r,reader,refresh=setup
    async def scenario(c):
        c.cookies.set(REFRESH_COOKIE,refresh)
        response=await c.get('/auth/session',headers={'sec-fetch-site':'same-origin'})
        csrf=response.json()['csrf_token'];assert response.status_code==200
        headers={'origin':'https://campus.invalid','x-csrf-token':csrf}
        minted=await c.post('/auth/session',headers=headers,json={});assert minted.status_code==200
        token=minted.json()['access_token'];assert 1<=minted.json()['expires_in']<=120
        denied=await c.get('/v1/context',headers={'origin':'https://campus.invalid','authorization':'Bearer '+token});assert denied.status_code==403
        c.cookies.clear()
        response=await c.get('/v1/context',headers={'origin':'https://campus.invalid','authorization':'Bearer '+token})
        assert response.json()=={'schema_version':1,'parent_channel':'own-parent','thread_channels':['own-thread']}
        c.cookies.set(REFRESH_COOKIE,refresh)
        response=await c.post('/auth/logout',headers=headers,json={});assert response.json()=={'logged_out':True}
        c.cookies.clear()
        response=await c.get('/v1/context',headers={'origin':'https://campus.invalid','authorization':'Bearer '+token});assert response.status_code==401
        assert response.headers['cache-control']=='no-store'
    run(setup,scenario)

@pytest.mark.parametrize('headers',[{'origin':'https://foreign.invalid'},{'origin':'https://campus.invalid','signature':'fake'},{'sec-fetch-site':'cross-site'}])
def test_rejected_requests_do_not_read_native_context(setup,headers):
    async def scenario(c):
        response=await c.get('/auth/session',headers=headers);assert response.status_code==403
        assert setup[2].calls==0
    run(setup,scenario)

def test_live_revocation_prevents_next_mint_and_invalidates_existing_access(setup):
    _,r,reader,refresh=setup;grant=r.repository.mint_access(refresh);reader.denied=True
    async def scenario(c):
        response=await c.get('/v1/context',headers={'origin':'https://campus.invalid','authorization':'Bearer '+grant.access_token});assert response.status_code==401
        with pytest.raises(BrowserDenied):r.repository.access_identity(grant.access_token)
    run(setup,scenario)
