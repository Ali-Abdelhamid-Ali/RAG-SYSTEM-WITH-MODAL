"""Raw-JSON same-origin facade. It neither accepts nor constructs S2S identity."""
import asyncio
import hmac
import re
from urllib.parse import urlsplit
from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse,RedirectResponse
from starlette.exceptions import HTTPException
from starlette.concurrency import run_in_threadpool
from scr.stores.browser_sessions.contracts import FAMILY_SECONDS,TRANSACTION_SECONDS,BrowserDenied,BrowserRateLimited,navigation_thread
from scr.integrations.service_auth import error_envelope
from .oauth_client import ProviderRejected,ProviderUnavailable,strict_json

TRANSACTION_COOKIE='__Host-raven_assistant_transaction'
REFRESH_COOKIE='__Host-raven_assistant_refresh'
class BrowserForbidden(PermissionError):pass

def _headers(request):
    out={}
    for key,value in request.scope['headers']:
        key=key.decode('latin1').lower()
        if key in out and key in {'authorization','cookie','host','origin','referer','x-csrf-token','sec-fetch-site','content-length','content-type'}:raise BrowserForbidden('duplicate_header')
        out[key]=value.decode('latin1')
    if any(k in out for k in ('signature','signature-input','content-digest','x-raven-owner','x-raven-channel','x-raven-site','x-chat-owner')):raise BrowserForbidden('mixed_credentials')
    return out

def _cookies(raw):
    out={}
    if not raw:return out
    for part in raw.split(';'):
        key,sep,value=part.strip().partition('=')
        # Native Frappe cookies are ambient same-origin data, never identity.
        if key not in {TRANSACTION_COOKIE,REFRESH_COOKIE}:continue
        if not sep or key in out or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',value):raise BrowserForbidden('cookies_invalid')
        out[key]=value
    return out

def _fence(request,settings,path,headers):
    if headers.get('host')!=settings.internal_authority:raise BrowserForbidden('authority_denied')
    if path not in {'/auth/start','/auth/callback'}:
        if request.url.query:raise BrowserForbidden('query_denied')
        origin=headers.get('origin')
        if origin is not None and origin!=settings.public_origin:raise BrowserForbidden('origin_denied')
        if origin is None:
            if request.method!='GET':raise BrowserForbidden('origin_required')
            ref=headers.get('referer','');parsed=urlsplit(ref)
            same_ref=(parsed.scheme+'://'+parsed.netloc)==settings.public_origin
            if not (headers.get('sec-fetch-site')=='same-origin' or same_ref) or headers.get('sec-fetch-site') in {'same-site','cross-site'} or ref and not same_ref:raise BrowserForbidden('origin_required')
    elif headers.get('origin') not in (None,settings.public_origin):raise BrowserForbidden('navigation_origin_denied')
    if path=='/auth/start':
        pairs=request.query_params.multi_items()
        if len(pairs)>1 or any(key!='thread' for key,value in pairs):raise BrowserForbidden('navigation_query_denied')
        if pairs:navigation_thread(pairs[0][1])

def _path(request):
    path=request.scope['path'];root=request.scope.get('root_path','')
    return path[len(root):] if root and path.startswith(root+'/') else path
async def _body(request,maximum=4096):
    chunks=bytearray()
    async with asyncio.timeout(5):
        async for part in request.stream():
            chunks.extend(part)
            if len(chunks)>maximum:raise ValueError('body_limit')
    if not chunks:return {}
    value=strict_json(chunks)
    if not isinstance(value,dict):raise ValueError('body_invalid')
    return value

def _refresh(response,value,max_age=FAMILY_SECONDS):
    response.set_cookie(REFRESH_COOKIE,value,max_age=max_age,secure=True,httponly=True,samesite='strict',path='/')
def _clear(response):
    response.set_cookie(REFRESH_COOKIE,'',max_age=0,secure=True,httponly=True,samesite='strict',path='/')
    response.set_cookie(TRANSACTION_COOKIE,'',max_age=0,secure=True,httponly=True,samesite='lax',path='/')

def _grant(value):
    if type(value.expires_in) is not int or not 1<=value.expires_in<=120:raise BrowserDenied('access_expired')
    return {'access_token':value.access_token,'token_type':'Bearer','expires_in':value.expires_in}

def _refusal(request,code,status_code):
    """WS5: every refusal in the canonical ``ApiErrorResponse`` envelope.

    ``detail`` keeps the fixed code this facade always returned, so a client
    reading it sees no change; ``error`` and the server-minted ``request_id``
    are added.  Nothing request-derived ever reaches the body.
    """
    return JSONResponse(error_envelope(error=code,detail=code,request_id=getattr(request.state,'request_id',None)),status_code=status_code)

def create_browser_auth_app(settings,get_runtime):
    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
    @app.exception_handler(HTTPException)
    async def rejected(request,error):return _refusal(request,'not_found' if error.status_code==404 else 'request_rejected',error.status_code)
    @app.middleware('http')
    async def boundary(request,call_next):
        try:
            headers=_headers(request);path=_path(request)
            _fence(request,settings,path,headers)
            jar=_cookies(headers.get('cookie'))
            if path.startswith('/auth/') and 'authorization' in headers:raise BrowserForbidden('bearer_on_auth')
            if not path.startswith('/auth/') and headers.get('cookie'):raise BrowserForbidden('cookies_on_bearer')
            request.state.browser_headers=headers;request.state.browser_cookies=jar
            response=await call_next(request)
        except BrowserForbidden:response=_refusal(request,'forbidden',403)
        except (BrowserDenied,ProviderRejected):response=_refusal(request,'unauthorized',401)
        except BrowserRateLimited:response=_refusal(request,'rate_limited',429)
        except (ProviderUnavailable,RuntimeError):response=_refusal(request,'upstream_unavailable',503)
        except (ValueError,TypeError,KeyError,TimeoutError):response=_refusal(request,'invalid_request',422)
        except Exception:response=_refusal(request,'unavailable',503)
        response.headers.update({'Cache-Control':'no-store','Pragma':'no-cache','Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff'})
        return response
    def runtime():
        value=get_runtime()
        if value is None:raise HTTPException(status_code=404)
        return value
    async def start(request:Request):
        r=runtime();state,challenge=await run_in_threadpool(r.repository.new_transaction,request.query_params.get('thread'))
        response=RedirectResponse(r.provider.authorize_url(state,challenge),status_code=303)
        response.set_cookie(TRANSACTION_COOKIE,state,max_age=TRANSACTION_SECONDS,secure=True,httponly=True,samesite='lax',path='/')
        return response
    async def callback(request:Request):
        r=runtime();pairs=request.query_params.multi_items()
        if len({k for k,v in pairs})!=len(pairs) or set(request.query_params)-{'code','state','error','error_description'}:raise BrowserForbidden('callback_parameters')
        state=request.query_params.get('state','');code=None if request.query_params.get('error') else request.query_params.get('code')
        refresh,completion=await r.exchange(state,request.state.browser_cookies.get(TRANSACTION_COOKIE),code)
        response=RedirectResponse(completion,status_code=303);_refresh(response,refresh)
        response.set_cookie(TRANSACTION_COOKIE,'',max_age=0,secure=True,httponly=True,samesite='lax',path='/');return response
    async def session_get(request:Request):
        r=runtime();refresh=request.state.browser_cookies.get(REFRESH_COOKIE)
        if not refresh:return JSONResponse({'authenticated':False,'csrf_token':None})
        try:family=await r.identity_for_refresh(refresh)
        except BrowserDenied:
            response=JSONResponse({'authenticated':False,'csrf_token':None});_clear(response);return response
        await r.live_context(family.identity,family)
        return JSONResponse({'authenticated':True,'csrf_token':r.repository.csrf(family)})
    async def auth_post(request:Request):
        r=runtime();body=await _body(request)
        if body!={}:raise ValueError('empty_object_required')
        csrf=request.state.browser_headers.get('x-csrf-token')
        if type(csrf) is not str or len(csrf)!=43:raise BrowserForbidden('csrf_required')
        refresh=request.state.browser_cookies.get(REFRESH_COOKIE);logout=_path(request)=='/auth/logout'
        if not refresh:
            if not logout:raise BrowserDenied('refresh_missing')
            response=JSONResponse({'logged_out':True});_clear(response);return response
        family=await r.identity_for_refresh(refresh,logout=logout)
        try:r.repository.validate_csrf(family,csrf)
        except BrowserDenied:raise BrowserForbidden('csrf_denied') from None
        if logout:
            await run_in_threadpool(r.repository.revoke_family,family.id);response=JSONResponse({'logged_out':True});_clear(response);return response
        await r.live_context(family.identity,family)
        if _path(request)=='/auth/refresh':
            grant=await run_in_threadpool(r.repository.rotate,refresh);response=JSONResponse(_grant(grant.access));_refresh(response,grant.refresh_token,max_age=max(0,grant.access.family.expires-r.repository._now()));return response
        grant=await run_in_threadpool(r.repository.mint_access,refresh);return JSONResponse(_grant(grant))
    async def bearer(request):
        r=runtime();header=request.state.browser_headers.get('authorization','')
        if not re.fullmatch(r'Bearer [A-Za-z0-9_-]{1,256}',header):raise BrowserDenied('bearer_required')
        family=await run_in_threadpool(r.repository.access_identity,header[7:]);context=await r.live_context(family.identity,family)
        return r,family,context
    async def context(request:Request):
        r,family,current=await bearer(request);return JSONResponse(current.public())
    async def status(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'job_id'} or type(body['job_id']) is not str or not re.fullmatch(r'[a-f0-9-]{36}',body['job_id']):raise ValueError('job_id_only')
        return JSONResponse(await r.status(family,body['job_id'],current))
    async def submit(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','question_message_id','source_revision'}:raise ValueError('source_ids_only')
        return JSONResponse(await r.handoff.submit(family.identity,current,body['channel_id'],body['question_message_id'],body['source_revision'],request),status_code=202)
    async def pending(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','cursor'}:raise ValueError('pending_scope_only')
        return JSONResponse(await r.handoff.pending(family.identity,current,body['channel_id'],body['cursor']))
    async def library_tree(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id'}:raise ValueError('library_scope_only')
        return JSONResponse(await r.library.tree(request,identity=family.identity,context=current,channel=body['channel_id']))
    async def library_selection(request:Request):
        r,family,current=await bearer(request);body=await _body(request,maximum=16384)
        if set(body)!={'channel_id','courses'}:raise ValueError('library_selection_only')
        return JSONResponse(await r.library.selection(request,identity=family.identity,context=current,channel=body['channel_id'],courses=body['courses']))
    async def library_attachments(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','cursor'}:raise ValueError('library_attachments_only')
        return JSONResponse(await r.library.attachments(request,identity=family.identity,context=current,channel=body['channel_id'],cursor=body['cursor']))
    async def library_private_files(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','course_ref'}:raise ValueError('library_files_only')
        return JSONResponse(await r.library.private_files(request,identity=family.identity,context=current,channel=body['channel_id'],course=body['course_ref']))
    async def library_pdf(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','source_message_id','course_ref'}:raise ValueError('native_pdf_only')
        return JSONResponse(await r.library.stage_pdf(request,identity=family.identity,context=current,channel=body['channel_id'],source=body['source_message_id'],course=body['course_ref']),status_code=202)
    async def library_status(request:Request):
        r,family,current=await bearer(request);body=await _body(request)
        if set(body)!={'channel_id','job_id'}:raise ValueError('library_job_only')
        return JSONResponse(await r.library.status(request,identity=family.identity,context=current,channel=body['channel_id'],job=body['job_id']))
    for method,path,handler in [('GET','/auth/start',start),('GET','/auth/callback',callback),('GET','/auth/session',session_get),('POST','/auth/session',auth_post),('POST','/auth/refresh',auth_post),('POST','/auth/logout',auth_post),('GET','/v1/context',context),('POST','/v1/jobs/status',status),('POST','/v1/jobs',submit),('POST','/v1/jobs/pending',pending),('POST','/v1/library/tree',library_tree),('POST','/v1/library/selection',library_selection),('POST','/v1/library/attachments',library_attachments),('POST','/v1/library/private-files',library_private_files),('POST','/v1/library/pdf',library_pdf),('POST','/v1/library/status',library_status)]:app.add_api_route(path,handler,methods=[method])
    return app
