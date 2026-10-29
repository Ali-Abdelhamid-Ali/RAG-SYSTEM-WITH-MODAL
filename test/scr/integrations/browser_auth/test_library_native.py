import asyncio
import base64
from hashlib import sha256
from types import SimpleNamespace as NS
import httpx
import pytest
from scr.integrations.browser_auth.library_native import NativeBrowserLibraryClient,MAX_PDF_BYTES
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose
from scr.stores.browser_sessions.contracts import BrowserDenied

CONTENT=b'%PDF-1.7\nsynthetic private PDF'
class Raw(httpx.AsyncByteStream):
    def __init__(self,body):self.body=body
    async def __aiter__(self):
        for start in range(0,len(self.body),7):yield self.body[start:start+7]

def run_case(headers=None,body=CONTENT,status=200):
    async def scenario():
        def native(request):
            assert request.url.path=='/api/method/raven_chat_bridge.api.read_browser_private_pdf'
            assert b'"owner_user_id":"owner-a"' in request.content and b'"source_message_id":"source-a"' in request.content
            assert 'signature' in request.headers and 'cookie' not in request.headers
            h={'Content-Type':'application/pdf','Content-Length':str(len(CONTENT)),'X-Raven-Source-Message':'source-a','X-Raven-Source-Channel':'thread-a','X-Raven-File-SHA256':sha256(CONTENT).hexdigest(),'X-Raven-File-Name':base64.urlsafe_b64encode('study.pdf'.encode()).decode().rstrip('=')}
            h.update(headers or {})
            return httpx.Response(status,headers=h,stream=Raw(body))
        auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api.localhost',keys=(ServiceKey(key_id='read',purpose=ServicePurpose.NATIVE_READ,site='campus.invalid',secret=b'r'*32),),replay_redis_url='redis://localhost:6379/9')
        async with httpx.AsyncClient(transport=httpx.MockTransport(native)) as transport:
            client=NS(settings=NS(provider_origin='https://campus.invalid',site='campus.invalid',request_timeout=2),auth=auth,client=transport)
            return await NativeBrowserLibraryClient(NS(client=client)).read_pdf('owner-a','thread-a','source-a')
    return asyncio.run(scenario())

def test_native_pdf_binary_stream_digest_and_binding():
    value=run_case()
    assert value.content==CONTENT and value.filename=='study.pdf' and value.digest==sha256(CONTENT).hexdigest()

@pytest.mark.parametrize('headers,body',[
    ({'X-Raven-Source-Message':'foreign'},CONTENT),
    ({'X-Raven-Source-Channel':'foreign'},CONTENT),
    ({'X-Raven-File-SHA256':'b'*64},CONTENT),
    ({'Content-Length':str(MAX_PDF_BYTES+1)},CONTENT),
    ({'Content-Length':'1'},CONTENT),
    ({'Content-Type':'text/html'},CONTENT),
    ({'Content-Encoding':'gzip'},CONTENT),
    ({'X-Raven-File-Name':base64.urlsafe_b64encode(b'../secret.pdf').decode().rstrip('=')},CONTENT),
    ({},b'%PDF-tampered'),
])
def test_pdf_tamper_oversize_wrong_binding_and_path_are_denied(headers,body):
    with pytest.raises(BrowserDenied):run_case(headers,body)

def test_foreign_native_file_status_is_denied():
    with pytest.raises(BrowserDenied):run_case(status=403)
