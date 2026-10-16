import asyncio,json
from types import SimpleNamespace as N
import httpx
import pytest
from scr.integrations.browser_auth import context as module
from scr.integrations.browser_auth.config import BrowserAuthSettings
from scr.stores.browser_sessions.contracts import BrowserIdentity
from test.scr.integrations.browser_auth.test_oauth_client import Bytes

def test_production_native_client_does_not_replay_upstream_set_cookie(monkeypatch):
    requests=[];original=httpx.AsyncClient
    def handler(request):
        requests.append(request)
        assert 'cookie' not in request.headers
        payload={'message':{'schema_version':1,'owner_user_id':'student-a','parent_channel':'own-parent','thread_channels':[]}}
        return httpx.Response(200,headers={'set-cookie':'sid=native-session; Path=/'},stream=Bytes(json.dumps(payload).encode()))
    def client(**kwargs):
        assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
        return original(transport=httpx.MockTransport(handler),**kwargs)
    monkeypatch.setattr(module.httpx,'AsyncClient',client)
    signed=[]
    def sign(**kwargs):signed.append(kwargs);return {'content-type':'application/json'}
    monkeypatch.setattr(module,'sign_service_request',sign)
    async def scenario():
        settings=N(site='campus.invalid',context_url='https://campus.invalid/api/method/raven_chat_bridge.api.native_browser_context',request_timeout=2,tls_context=lambda:True)
        client=module.NativeBrowserContextClient(settings,N(mode='signed'))
        try:
            for _ in range(2):assert (await client.live(BrowserIdentity('https://campus.invalid','subject-a','student-a'))).parent_channel=='own-parent'
        finally:await client.close()
    asyncio.run(scenario())
    assert len(requests)==2 and len(signed)==2
    assert all(k['owner_user_id']=='student-a' and k['channel_id'] is None and k['site']=='campus.invalid' for k in signed)

@pytest.mark.parametrize('site',['foreign.invalid','CAMPUS.invalid','campus.invalid:443'])
def test_browser_settings_refuse_provider_hostname_tenant_mismatch(site):
    with pytest.raises(ValueError,match='browser_provider_site_mismatch'):
        BrowserAuthSettings(public_origin='https://campus.invalid',provider_origin='https://campus.invalid',provider_issuer='https://campus.invalid',internal_authority='api:8000',client_id='synthetic',client_secret_file='/private/synthetic-client',seal_key_file='/private/synthetic-seal',site=site,context_url='https://campus.invalid/api/method/raven_chat_bridge.api.native_browser_context')
