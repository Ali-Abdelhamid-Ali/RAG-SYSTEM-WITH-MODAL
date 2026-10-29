import asyncio
import httpx
from scr.main import create_app

def test_opt_in_main_mount_uses_browser_boundary_not_service_bearer_fallback(monkeypatch):
    values={'RAVEN_BROWSER_AUTH_ENABLED':'true','RAVEN_BROWSER_PUBLIC_ORIGIN':'https://campus.invalid','RAVEN_BROWSER_PROVIDER_ORIGIN':'https://campus.invalid','RAVEN_BROWSER_PROVIDER_ISSUER':'https://campus.invalid','RAVEN_BROWSER_INTERNAL_AUTHORITY':'api:8000','RAVEN_BROWSER_CLIENT_ID':'synthetic','RAVEN_BROWSER_CLIENT_SECRET_FILE':'/private/synthetic-client','RAVEN_BROWSER_SEAL_KEY_FILE':'/private/synthetic-seal','RAVEN_CHAT_SITE':'campus.invalid','RAVEN_BROWSER_CONTEXT_URL':'https://campus.invalid/api/method/raven_chat_bridge.api.native_browser_context'}
    for key,value in values.items():monkeypatch.setenv(key,value)
    app=create_app()
    async def scenario():
        # No lifespan: secrets, DB and provider are intentionally not initialized.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://api:8000') as c:
            response=await c.get('/assistant-api/auth/session',headers={'origin':'https://campus.invalid'})
            assert response.status_code==404 and {k:v for k,v in response.json().items() if k!='request_id'}=={'error':'not_found','detail':'not_found'}
            response=await c.get('/assistant-api/auth/session',headers={'origin':'https://campus.invalid','authorization':'Bearer fake'})
            assert response.status_code==403 and {k:v for k,v in response.json().items() if k!='request_id'}=={'error':'forbidden','detail':'forbidden'}
    asyncio.run(scenario())
