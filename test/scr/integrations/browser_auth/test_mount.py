"""The production prefix is retained by nginx and consumed by the ASGI mount."""
import asyncio
import httpx
from fastapi import FastAPI
from test.scr.integrations.browser_auth.test_http import setup

def test_prefix_mount_preserves_raw_contract_and_rejects_forged_root_query(setup):
    inner=setup[0];outer=FastAPI();outer.mount('/assistant-api',inner)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=outer),base_url='https://campus.invalid') as c:
            response=await c.get('/assistant-api/auth/session',headers={'sec-fetch-site':'same-origin'})
            assert response.status_code==200 and response.json()=={'authenticated':False,'csrf_token':None}
            response=await c.get('/assistant-api/auth/session?owner_user_id=student-b',headers={'sec-fetch-site':'same-origin'})
            assert response.status_code==403 and setup[2].calls==0
    asyncio.run(scenario())
