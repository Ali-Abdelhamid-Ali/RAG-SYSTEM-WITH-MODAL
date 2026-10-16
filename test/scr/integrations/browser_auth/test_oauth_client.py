"""Provider HTTP contracts exercised without DNS, sockets or real credentials."""
import asyncio,json
from types import SimpleNamespace
import httpx
import pytest
from scr.integrations.browser_auth.oauth_client import NativeOAuthClient,ProviderRejected,ProviderUnavailable
class Bytes(httpx.AsyncByteStream):
    def __init__(self,data):self.data=data
    async def __aiter__(self):yield self.data

def test_fixed_provider_identity_and_revocation_contract():
    calls=[];revoked=[False]
    def handler(request):
        calls.append(request)
        assert request.url.host=='campus.invalid' and 'cookie' not in request.headers
        path=request.url.path
        if path.endswith('get_token'):
            assert b'code_verifier=verifier' in request.content
            result={'access_token':'ephemeral-access','refresh_token':'ephemeral-refresh','expires_in':300,'token_type':'Bearer','scope':'openid'}
        elif path.endswith('openid_profile'):result={'iss':'https://campus.invalid','sub':'native-sub-a'}
        elif path.endswith('revoke_token'):revoked[0]=True;result={}
        elif path.endswith('get_logged_user'):result={'message':'Guest' if revoked[0] else 'student-a'}
        else:raise AssertionError('unreviewed native endpoint')
        return httpx.Response(200,stream=Bytes(json.dumps(result).encode()))
    async def scenario():
        settings=SimpleNamespace(provider_origin='https://campus.invalid',provider_issuer='https://campus.invalid',redirect_uri='https://campus.invalid/assistant-api/auth/callback',client_id='synthetic-client',request_timeout=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider=NativeOAuthClient(settings,'synthetic-secret',client=client)
            response=await provider.exchange('code','verifier');identity=await provider.identity(provider.credentials(response))
            assert identity.owner_user_id=='student-a' and identity.subject=='native-sub-a'
            await provider.revoke(response)
            assert len(calls)==6 and revoked[0]
    asyncio.run(scenario())

@pytest.mark.parametrize('payload',[{'iss':'https://foreign.invalid','sub':'same'}, {'iss':'https://campus.invalid','sub':''}])
def test_native_subject_mismatch_rejected(payload):
    def handler(request):
        result={'message':'student-a'} if request.url.path.endswith('get_logged_user') else payload
        return httpx.Response(200,stream=Bytes(json.dumps(result).encode()))
    async def scenario():
        settings=SimpleNamespace(provider_origin='https://campus.invalid',provider_issuer='https://campus.invalid',request_timeout=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p=NativeOAuthClient(settings,'synthetic-secret',client=client)
            with pytest.raises(ProviderRejected):await p.identity(SimpleNamespace(access='synthetic-access'))
    asyncio.run(scenario())

def test_provider_redirect_is_not_followed_and_error_body_not_exposed():
    calls=[]
    def handler(request):calls.append(request);return httpx.Response(302,headers={'location':'https://foreign.invalid/secret'},stream=Bytes(b'synthetic-secret'))
    async def scenario():
        settings=SimpleNamespace(provider_origin='https://campus.invalid',request_timeout=2)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p=NativeOAuthClient(settings,'synthetic-secret',client=client)
            with pytest.raises(ProviderUnavailable) as caught:await p.call('logged_user',bearer='synthetic-access')
            assert 'synthetic-secret' not in str(caught.value) and len(calls)==1
    asyncio.run(scenario())
