"""Fresh owner-only signed reads. Browser credentials never become S2S credentials."""
from dataclasses import dataclass
import asyncio
import json
from http.cookiejar import CookieJar
import httpx
from scr.shared.service_auth import ServicePurpose,sign_service_request
from scr.stores.browser_sessions.contracts import BrowserDenied
from .oauth_client import ProviderUnavailable,strict_json,_NoCookies

@dataclass(frozen=True)
class BrowserContext:
    parent_channel: str
    thread_channels: tuple[str,...]
    def public(self):return {'schema_version':1,'parent_channel':self.parent_channel,'thread_channels':list(self.thread_channels)}
def identifier(value):
    if type(value) is not str or not 0<len(value)<=255 or value!=value.strip() or any(ord(c)<32 or ord(c)==127 for c in value) or any(c in value for c in '/?#\\'):
        raise BrowserDenied('native_context_invalid')
    return value

def verified_context(value,owner):
    if not isinstance(value,dict) or set(value)!={'schema_version','owner_user_id','parent_channel','thread_channels'} or type(value.get('schema_version')) is not int or value['schema_version']!=1 or value.get('owner_user_id')!=owner:raise BrowserDenied('native_context_invalid')
    parent=identifier(value['parent_channel']);threads=value['thread_channels']
    if type(threads) is not list or len(threads)>64 or any(identifier(t)==parent for t in threads) or len(set(threads))!=len(threads):raise BrowserDenied('native_context_invalid')
    return BrowserContext(parent,tuple(threads))
class NativeBrowserContextClient:
    def __init__(self,settings,service_auth_settings,*,client=None):
        if service_auth_settings.mode!='signed':raise ValueError('browser_context_requires_signed_service_auth')
        self.settings=settings;self.auth=service_auth_settings;self._owns=client is None
        self.client=client or httpx.AsyncClient(cookies=CookieJar(policy=_NoCookies()),verify=settings.tls_context(),follow_redirects=False,trust_env=False,timeout=settings.request_timeout)
    async def close(self):
        if self._owns:await self.client.aclose()
    async def live(self,identity):
        owner=identity.owner_user_id;body=json.dumps({'owner_user_id':owner},ensure_ascii=False,separators=(',',':')).encode()
        # Key selection belongs to our configured S2S client, never to a browser token or header.
        headers=sign_service_request(settings=self.auth,purpose=ServicePurpose.NATIVE_READ,site=self.settings.site,method='POST',transport_url=self.settings.context_url,body=body,owner_user_id=owner,channel_id=None)
        headers['Accept-Encoding']='identity'
        try:
            async with asyncio.timeout(self.settings.request_timeout):
                async with self.client.stream('POST',self.settings.context_url,headers=headers,content=body,follow_redirects=False) as response:
                    if response.status_code in (401,403,404):raise BrowserDenied('native_context_denied')
                    if response.status_code!=200 or response.headers.get('content-encoding','identity')!='identity':raise ProviderUnavailable('native_context_unavailable')
                    raw=bytearray()
                    async for part in response.aiter_raw():
                        raw.extend(part)
                        if len(raw)>65536:raise ProviderUnavailable('native_context_limit')
                    value=strict_json(raw)
        except (httpx.HTTPError,TimeoutError,ValueError):raise ProviderUnavailable('native_context_unavailable') from None
        if isinstance(value,dict) and set(value)=={'message'}:value=value['message']
        return verified_context(value,owner)
