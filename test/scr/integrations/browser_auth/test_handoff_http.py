"""Actual ASGI Bearer facade with explicit session/native port doubles."""
import asyncio
from types import SimpleNamespace as NS
import httpx
from scr.integrations.browser_auth.http import create_browser_auth_app
from scr.integrations.browser_auth.context import BrowserContext


def test_http_submit_server_identity_and_live_acl_no_browser_owner_or_text():
    async def scenario():
        calls=[]
        family=NS(identity=NS(owner_user_id='owner-a'))
        class Port:
            async def submit(self,identity,context,channel,message,revision,request):
                calls.append(('submit',identity.owner_user_id,channel,message,revision))
                return {'job_id':'owned-job'}
            async def pending(self,identity,context,channel,cursor):
                calls.append(('pending',identity.owner_user_id,channel,cursor))
                return {'items':[],'next_cursor':None}
        class Runtime:
            repository=NS(access_identity=lambda token:family)
            handoff=Port()
            async def live_context(self,identity,current):
                calls.append(('live',identity.owner_user_id))
                return BrowserContext('parent',('thread',))
        app=create_browser_auth_app(NS(internal_authority='campus.invalid',public_origin='https://campus.invalid'),lambda:Runtime())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://campus.invalid',headers={'Origin':'https://campus.invalid','Authorization':'Bearer opaque'}) as client:
            body={'channel_id':'thread','question_message_id':'source','source_revision':1}
            good=await client.post('/v1/jobs',json=body)
            assert good.status_code==202 and good.json()=={'job_id':'owned-job'}
            assert calls==[('live','owner-a'),('submit','owner-a','thread','source',1)]
            for extra in ({'owner_user_id':'owner-b'},{'question':'forged text'},{'library_selection':{}},{'image_attachment_id':'forged'}):
                calls.clear()
                response=await client.post('/v1/jobs',json={**body,**extra})
                assert response.status_code==422 and calls==[('live','owner-a')]
            calls.clear()
            result=await client.post('/v1/jobs/pending',json={'channel_id':'thread','cursor':None})
            assert result.status_code==200 and calls==[('live','owner-a'),('pending','owner-a','thread',None)]
            calls.clear()
            mixed=await client.post('/v1/jobs',json=body,headers={'Signature':'untrusted'})
            assert mixed.status_code==403 and calls==[]
    asyncio.run(scenario())
