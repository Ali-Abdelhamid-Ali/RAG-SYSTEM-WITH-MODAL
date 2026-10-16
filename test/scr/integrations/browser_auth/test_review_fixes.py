import asyncio
from types import SimpleNamespace as N
import httpx
import pytest
from scr.integrations.browser_auth.http import _cookies,REFRESH_COOKIE,TRANSACTION_COOKIE,BrowserForbidden,create_browser_auth_app
from scr.integrations.browser_auth.oauth_client import NativeOAuthClient,ProviderUnavailable
from scr.integrations.browser_auth.composition import validate_browser_tenant
from test.scr.integrations.browser_auth.test_http import setup,run
from test.scr.integrations.browser_auth.test_oauth_client import Bytes

@pytest.mark.parametrize('status',[400,401,403])
def test_revocation_proof_requires_native_unauthorized_not_bad_request(status):
    calls=[]
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith('revoke_token'):return httpx.Response(200,stream=Bytes(b'{}'))
        return httpx.Response(status,stream=Bytes(b'{"detail":"synthetic error"}'))
    async def scenario():
        settings=N(provider_origin='https://campus.invalid',client_id='synthetic-client',request_timeout=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider=NativeOAuthClient(settings,'synthetic-secret',client=client)
            if status==400:
                with pytest.raises(ProviderUnavailable):await provider.revoke({'access_token':'synthetic-access'})
            else:await provider.revoke({'access_token':'synthetic-access'})
        assert len(calls)==2
    asyncio.run(scenario())

def test_native_cookies_are_ignored_but_duplicate_owned_cookie_is_rejected():
    native='sid=native-session; user_id=student%40example.invalid; full_name=Student%20One; system_user=yes'
    assert _cookies(native)=={}
    assert _cookies(native+'; '+REFRESH_COOKIE+'=r_abc')=={REFRESH_COOKIE:'r_abc'}
    with pytest.raises(BrowserForbidden):_cookies(native+'; '+REFRESH_COOKIE+'=r_abc; '+REFRESH_COOKIE+'=r_xyz')
    with pytest.raises(BrowserForbidden):_cookies(native+'; '+TRANSACTION_COOKIE+'=bad%20token')

def test_auth_session_accepts_native_cookies_without_treating_sid_as_identity(setup):
    async def scenario(c):
        response=await c.get('/auth/session',headers={'sec-fetch-site':'same-origin','cookie':'sid=native; full_name=Student%20One; user_id=student-a; system_user=yes'})
        assert response.status_code==200 and response.json()=={'authenticated':False,'csrf_token':None}
        assert setup[2].calls==0
    run(setup,scenario)

def test_callback_ignores_native_cookies_and_passes_only_owned_state_cookie():
    calls=[]
    class Runtime:
        async def exchange(self,state,cookie,code):calls.append((state,cookie,code));return 'r_synthetic','https://campus.invalid/raven/dm-channel/own-parent'
    settings=N(internal_authority='campus.invalid',public_origin='https://campus.invalid')
    app=create_browser_auth_app(settings,lambda:Runtime())
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://campus.invalid') as c:
            response=await c.get('/auth/callback?state=state&code=code',headers={'cookie':'sid=native; full_name=Student%20One; '+TRANSACTION_COOKIE+'=owned-state'})
            assert response.status_code==303 and calls==[('state','owned-state','code')]
    asyncio.run(scenario())

@pytest.mark.parametrize('change',[{}, {'site':'foreign'}, {'source_url':'https://foreign.invalid/source'}])
def test_browser_tenant_uses_actual_native_site_and_origins(change):
    settings=N(site='campus.invalid',provider_origin='https://campus.invalid')
    native=N(site='campus.invalid',**{key:'https://campus.invalid/'+key for key in ('source_url','history_url','conversation_url','page_url')})
    for key,value in change.items():setattr(native,key,value)
    if change:
        with pytest.raises(RuntimeError):validate_browser_tenant(settings,N(site='campus.invalid'),native,'https://campus.invalid/callback')
    else:validate_browser_tenant(settings,N(site='campus.invalid'),native,'https://campus.invalid/callback')
