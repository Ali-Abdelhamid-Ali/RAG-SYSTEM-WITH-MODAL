"""Fixed TLS native Frappe OAuth calls; no bearer passthrough or cookie session."""
import asyncio
from dataclasses import dataclass,field
from http.cookiejar import CookieJar,DefaultCookiePolicy
import json
from urllib.parse import urlencode
import httpx
from scr.stores.browser_sessions.contracts import BrowserDenied,BrowserIdentity

ENDPOINTS={'authorize':'/api/method/frappe.integrations.oauth2.authorize','token':'/api/method/frappe.integrations.oauth2.get_token','userinfo':'/api/method/frappe.integrations.oauth2.openid_profile','logged_user':'/api/method/frappe.auth.get_logged_user','revoke':'/api/method/frappe.integrations.oauth2.revoke_token'}
class ProviderUnavailable(RuntimeError):pass
class ProviderRejected(BrowserDenied):
    def __init__(self,code,*,status_code=None):
        super().__init__(code)
        self.status_code=status_code
class _NoCookies(DefaultCookiePolicy):
    def set_ok(self,*args,**kwargs):return False
    def return_ok(self,*args,**kwargs):return False
@dataclass(frozen=True,repr=False)
class ProviderCredentials:
    access: str
    refresh: str | None=field(default=None,repr=False)
def _object(pairs):
    out={}
    for key,value in pairs:
        if key in out:raise ValueError('duplicate_json_key')
        out[key]=value
    return out

def strict_json(raw):
    return json.loads(raw,object_pairs_hook=_object,parse_constant=lambda value:(_ for _ in ()).throw(ValueError('json_constant')))
class NativeOAuthClient:
    def __init__(self,settings,client_secret,*,client=None):
        if type(client_secret) is not str or not 0<len(client_secret)<=512 or any(ord(c)<33 for c in client_secret):raise ValueError('browser_client_secret_invalid')
        self.settings=settings;self._secret=client_secret;self._owns=client is None
        self._client=client or httpx.AsyncClient(verify=settings.tls_context(),cookies=CookieJar(policy=_NoCookies()),follow_redirects=False,trust_env=False,timeout=settings.request_timeout)
    def __repr__(self):return 'NativeOAuthClient(<redacted>)'
    async def close(self):
        self._secret=None
        if self._owns:await self._client.aclose()
    def authorize_url(self,state,challenge):
        return self.settings.provider_origin+ENDPOINTS['authorize']+'?'+urlencode({'client_id':self.settings.client_id,'response_type':'code','redirect_uri':self.settings.redirect_uri,'scope':'openid','state':state,'code_challenge':challenge,'code_challenge_method':'S256'})
    async def call(self,endpoint,*,method='GET',form=None,bearer=None):
        if endpoint not in ENDPOINTS or endpoint=='authorize':raise ValueError('provider_route_refused')
        headers={'Accept':'application/json','Accept-Encoding':'identity'}
        if bearer:headers['Authorization']='Bearer '+bearer
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                async with self._client.stream(method,self.settings.provider_origin+ENDPOINTS[endpoint],headers=headers,data=form,follow_redirects=False) as response:
                    if response.status_code in (400,401,403):raise ProviderRejected('provider_rejected',status_code=response.status_code)
                    if response.status_code!=200 or response.headers.get('content-encoding','identity')!='identity':raise ProviderUnavailable('provider_unavailable')
                    raw=bytearray()
                    async for part in response.aiter_raw():
                        raw.extend(part)
                        if len(raw)>131072:raise ProviderUnavailable('provider_response_limit')
                    if endpoint=='revoke' and not raw:return {}
                    value=strict_json(raw)
                    if not isinstance(value,dict):raise ProviderUnavailable('provider_response_invalid')
                    return value
        except (httpx.HTTPError,TimeoutError,ValueError):raise ProviderUnavailable('provider_unavailable') from None
    async def exchange(self,code,verifier):
        return await self.call('token',method='POST',form={'grant_type':'authorization_code','client_id':self.settings.client_id,'client_secret':self._secret,'redirect_uri':self.settings.redirect_uri,'code':code,'code_verifier':verifier})
    def credentials(self,value):
        access=value.get('access_token');refresh=value.get('refresh_token');expires=value.get('expires_in')
        if type(access) is not str or not 0<len(access)<=4096 or any(ord(c)<33 for c in access) or refresh is not None and (type(refresh) is not str or not 0<len(refresh)<=4096 or any(ord(c)<33 for c in refresh)) or (type(value.get('token_type')) is not str or value['token_type'].lower()!='bearer') or value.get('scope')!='openid' or type(expires) is not int or expires<=0:raise ProviderRejected('provider_credentials_invalid')
        return ProviderCredentials(access,refresh)
    async def identity(self,credentials):
        logged=await self.call('logged_user',bearer=credentials.access);owner=logged.get('message')
        if type(owner) is not str or not 0<len(owner)<=255 or owner!=owner.strip() or owner=='Guest' or any(ord(c)<32 for c in owner):raise ProviderRejected('native_owner_invalid')
        info=await self.call('userinfo',bearer=credentials.access);subject=info.get('sub')
        if info.get('iss')!=self.settings.provider_issuer or type(subject) is not str or not 0<len(subject)<=255 or subject!=subject.strip() or any(ord(c)<32 for c in subject):raise ProviderRejected('native_subject_invalid')
        return BrowserIdentity(self.settings.provider_issuer,subject,owner)
    async def revoke(self,value):
        # May be called on a rejected response: consider only bounded native token fields.
        access=value.get('access_token')
        for hint,key in [('access_token','access_token'),('refresh_token','refresh_token')]:
            token=value.get(key)
            if type(token) is str and 0<len(token)<=4096 and not any(ord(c)<33 for c in token):
                await self.call('revoke',method='POST',form={'token':token,'token_type_hint':hint,'client_id':self.settings.client_id,'client_secret':self._secret})
        if type(access) is not str or not access:raise ProviderUnavailable('provider_revocation_unconfirmed')
        try:logged=await self.call('logged_user',bearer=access)
        except ProviderRejected as error:
            if error.status_code in (401,403):return
            raise ProviderUnavailable('provider_revocation_unconfirmed') from None
        if logged.get('message')!='Guest':raise ProviderUnavailable('provider_revocation_unconfirmed')
