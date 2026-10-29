"""Signed metadata and bounded binary ports; browser input is never a source URL."""
import asyncio
import base64
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import httpx
from scr.shared.service_auth import ServicePurpose, sign_service_request
from scr.stores.browser_sessions.contracts import BrowserDenied
from .context import identifier
from .oauth_client import ProviderUnavailable

MAX_PDF_BYTES = 50 * 1024 * 1024
@dataclass(frozen=True)
class NativePrivatePdf:
    source_message_id: str
    filename: str
    digest: str
    content: bytes

class NativeBrowserLibraryClient:
    def __init__(self, handoff):self.handoff=handoff
    async def save_selection(self, owner, channel, courses):
        payload={'owner_user_id':owner,'channel_id':channel,'courses':courses}
        value=await self.handoff._call('save_browser_library_selection',payload,write=True)
        if value!={'schema_version':1,'channel_id':channel,'saved':True}:
            raise ProviderUnavailable('native_selection_ack_invalid')
    async def preference(self, owner, channel):
        value=await self.handoff._call('native_browser_library_preference',{'owner_user_id':owner,'channel_id':channel})
        if (type(value)is not dict or set(value)!={'schema_version','owner_user_id','channel_id','courses'}
                or type(value['schema_version'])is not int or value['schema_version']!=1
                or value['owner_user_id']!=owner or value['channel_id']!=channel
                or (value['courses']is not None and (type(value['courses'])is not list or len(value['courses'])>8))):
            raise BrowserDenied('native_preference_invalid')
        return value['courses']
    async def attachments(self, owner, channel, cursor):
        value=await self.handoff._call('native_browser_pdf_attachments',{'owner_user_id':owner,'channel_id':channel,'cursor':cursor})
        if (type(value)is not dict or set(value)!={'schema_version','owner_user_id','channel_id','items','next_cursor'}
                or type(value['schema_version'])is not int or value['schema_version']!=1
                or value['owner_user_id']!=owner or value['channel_id']!=channel
                or type(value['items'])is not list or len(value['items'])>32):
            raise BrowserDenied('native_attachments_invalid')
        names=set()
        for row in value['items']:
            if (type(row)is not dict or set(row)!={'source_message_id','filename','byte_size'}
                    or type(row['byte_size'])is not int or not 0<row['byte_size']<=MAX_PDF_BYTES):
                raise BrowserDenied('native_attachments_invalid')
            name=identifier(row['source_message_id']);filename=identifier(row['filename'])
            if name in names or not filename.lower().endswith('.pdf'):
                raise BrowserDenied('native_attachments_invalid')
            names.add(name)
        cursor_out=value['next_cursor']
        if cursor_out is not None and (len(value['items'])!=32 or identifier(cursor_out)!=value['items'][-1]['source_message_id'] or cursor_out==cursor):
            raise BrowserDenied('native_attachments_invalid')
        return {'items':value['items'],'next_cursor':cursor_out}
    async def read_pdf(self, owner, channel, message):
        identifier(channel);identifier(message)
        client=self.handoff.client;settings=client.settings
        url=settings.provider_origin+'/api/method/raven_chat_bridge.api.read_browser_private_pdf'
        body=json.dumps({'owner_user_id':owner,'channel_id':channel,'source_message_id':message},ensure_ascii=False,separators=(',',':')).encode()
        headers=sign_service_request(settings=client.auth,purpose=ServicePurpose.NATIVE_READ,
            site=settings.site,method='POST',transport_url=url,body=body,owner_user_id=owner,channel_id=channel)
        headers['Accept-Encoding']='identity'
        try:
            async with asyncio.timeout(settings.request_timeout):
                async with client.client.stream('POST',url,headers=headers,content=body,follow_redirects=False) as response:
                    if response.status_code in (401,403,404):raise BrowserDenied('native_pdf_denied')
                    if response.status_code!=200:raise ProviderUnavailable('native_pdf_unavailable')
                    h=response.headers
                    if (h.get('content-type','').split(';')[0]!='application/pdf' or h.get('content-encoding','identity')!='identity'
                            or h.get('x-raven-source-message')!=message or h.get('x-raven-source-channel')!=channel):
                        raise BrowserDenied('native_pdf_binding_invalid')
                    length=h.get('content-length','');digest=h.get('x-raven-file-sha256','');encoded=h.get('x-raven-file-name','')
                    if not re.fullmatch(r'[1-9][0-9]{0,8}',length) or int(length)>MAX_PDF_BYTES or not re.fullmatch(r'[a-f0-9]{64}',digest) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}',encoded):
                        raise BrowserDenied('native_pdf_metadata_invalid')
                    try:filename=base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)).decode('utf-8')
                    except (ValueError,UnicodeError):raise BrowserDenied('native_pdf_metadata_invalid') from None
                    identifier(filename)
                    if not filename.lower().endswith('.pdf'):raise BrowserDenied('native_pdf_metadata_invalid')
                    content=bytearray();hasher=sha256()
                    async for chunk in response.aiter_raw():
                        if len(content)+len(chunk)>int(length) or len(content)+len(chunk)>MAX_PDF_BYTES:
                            raise BrowserDenied('native_pdf_limit')
                        hasher.update(chunk);content.extend(chunk)
                    if len(content)!=int(length) or hasher.hexdigest()!=digest or not content.startswith(b'%PDF-'):
                        raise BrowserDenied('native_pdf_digest_invalid')
        except (httpx.HTTPError,TimeoutError):raise ProviderUnavailable('native_pdf_unavailable') from None
        return NativePrivatePdf(message,filename,digest,bytes(content))
