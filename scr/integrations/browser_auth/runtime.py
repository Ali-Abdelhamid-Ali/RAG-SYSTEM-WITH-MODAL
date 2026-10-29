"""Browser use cases depend on owned ports, not forged service principals."""
from urllib.parse import quote
from starlette.concurrency import run_in_threadpool
from scr.stores.browser_sessions.contracts import BrowserDenied

class BrowserRuntime:
    def __init__(self,settings,repository,provider,context_reader,status_reader):
        self.settings=settings;self.repository=repository;self.provider=provider;self.context_reader=context_reader;self.status_reader=status_reader
    async def live_context(self,identity,family=None):
        try:return await self.context_reader.live(identity)
        except BrowserDenied:
            if family is not None:await run_in_threadpool(self.repository.revoke_family,family.id)
            raise
    async def identity_for_refresh(self,refresh,*,logout=False):
        method=self.repository.family_for_logout if logout else self.repository.refresh_identity
        return await run_in_threadpool(method,refresh)
    async def exchange(self,state,cookie,code):
        claim=await run_in_threadpool(self.repository.claim_transaction_details,state,cookie)
        upstream=None;revoke_attempted=False
        try:
            if type(code) is not str or not 0<len(code)<=512 or any(ord(c)<33 for c in code):raise BrowserDenied('oauth_callback_denied')
            upstream=await self.provider.exchange(code,claim.verifier)
            credentials=self.provider.credentials(upstream)
            identity=await self.provider.identity(credentials)
            context=await self.live_context(identity)
            revoke_attempted=True;await self.provider.revoke(upstream)
            refresh=await run_in_threadpool(self.repository.create_family,identity)
            await run_in_threadpool(self.repository.finish_transaction,state,True)
            # Fixed server-derived native parent, never a browser return URL.
            completion=self.settings.public_origin+'/raven/dm-channel/'+quote(context.parent_channel,safe='')
            if claim.thread_channel is not None and claim.thread_channel in context.thread_channels:
                completion+='/thread/'+quote(claim.thread_channel,safe='')
            completion+='#raven-assistant-auth-return'
            return refresh,completion
        except BaseException:
            if upstream is not None and not revoke_attempted:
                try:await self.provider.revoke(upstream)
                except Exception:pass
            await run_in_threadpool(self.repository.finish_transaction,state,False)
            raise
    async def status(self,family,job_id,context):
        return await self.status_reader.status(identity=family.identity,job_id=job_id,context=context)
    async def close(self):
        try:await self.provider.close()
        finally:await self.context_reader.close()
