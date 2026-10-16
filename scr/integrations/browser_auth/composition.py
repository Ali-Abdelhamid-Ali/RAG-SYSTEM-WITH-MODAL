"""Application wiring and the narrow adapter to existing answer-read use cases."""
from uuid import UUID
from urllib.parse import urlsplit
import os
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
from scr.DB.models.browser_session import BrowserAuthGate
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.access import StudentAccessContext
from scr.stores.browser_sessions.repository import BrowserSessionRepository
from scr.stores.browser_sessions.contracts import BrowserDenied
from .config import BrowserAuthSettings,private_bytes
from .context import NativeBrowserContextClient
from .http import create_browser_auth_app
from .oauth_client import NativeOAuthClient,ProviderUnavailable
from .runtime import BrowserRuntime
from .handoff import NativeBrowserHandoff
from .library_native import NativeBrowserLibraryClient

class NativeBrowserStatusReader:
    def __init__(self,app,site):self.app=app;self.site=site
    async def status(self,*,identity,job_id,context):
        try:key=UUID(job_id)
        except (ValueError,TypeError):raise BrowserDenied('job_not_found') from None
        if str(key)!=job_id:raise BrowserDenied('job_not_found')
        factory=self.app.state.raven_chat_session_factory
        def metadata():
            with factory() as s:
                return s.execute(select(RagChatJob.owner_user_id,RagChatJob.site,RagChatJob.channel_id,RagChatJob.question_message_id,RagChatJob.source_revision).where(RagChatJob.id==key,RagChatJob.kind=='answer',RagChatJob.owner_user_id==identity.owner_user_id,RagChatJob.site==self.site)).one_or_none()
        row=await run_in_threadpool(metadata)
        if row is None or row.owner_user_id!=identity.owner_user_id or row.site!=self.site or row.channel_id not in {context.parent_channel,*context.thread_channels}:raise BrowserDenied('job_not_found')
        lifecycle=getattr(self.app.state,'raven_native_job_lifecycle',None);service=getattr(self.app.state,'raven_metadata_service',None)
        if lifecycle is None or service is None:raise ProviderUnavailable('native_runtime_unavailable')
        access=StudentAccessContext(user_id=identity.owner_user_id,role='student',course_offering_ids=())
        # The existing public lifecycle owns source-revision and native ACL proof.
        try:
            source=await run_in_threadpool(lifecycle.resolve_question,access=access,channel_id=row.channel_id,message_id=row.question_message_id)
        except PermissionError:raise BrowserDenied('job_not_found') from None
        except Exception:raise ProviderUnavailable('native_source_unavailable') from None
        if (source.owner_user_id,source.site,source.conversation_channel_id,source.message_id,source.source_revision)!=(identity.owner_user_id,self.site,row.channel_id,row.question_message_id,row.source_revision):raise BrowserDenied('job_not_found')
        try:return await service.job_status(owner_user_id=identity.owner_user_id,channel_id=row.channel_id,question_message_id=row.question_message_id,source_revision=row.source_revision)
        except PermissionError:raise BrowserDenied('job_not_found') from None

def validate_browser_tenant(settings,chat_settings,native_settings,callback_url):
    """All trusted readers must describe one tenant before any OAuth request."""
    if chat_settings is None or native_settings is None or chat_settings.site!=settings.site or native_settings.site!=settings.site:
        raise RuntimeError('browser_native_tenant_mismatch')
    for value in (callback_url,native_settings.source_url,native_settings.history_url,native_settings.conversation_url,native_settings.page_url):
        parsed=urlsplit(value)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.scheme+'://'+parsed.netloc!=settings.provider_origin:
            raise RuntimeError('browser_native_origin_mismatch')

def install_browser_auth(app):
    settings=BrowserAuthSettings.from_environment()
    app.state.browser_auth_settings=settings;app.state.browser_auth_runtime=None
    if settings is not None:
        browser_app=create_browser_auth_app(settings,lambda:getattr(app.state,'browser_auth_runtime',None))
        # Both transport facades use the same composed application ports.
        browser_app.state=app.state
        app.mount(settings.prefix,browser_app)

async def initialize_browser_auth(app):
    settings=getattr(app.state,'browser_auth_settings',None)
    if settings is None:return
    factory=getattr(app.state,'raven_chat_session_factory',None)
    auth=getattr(app.state,'raven_service_auth_settings',None)
    if factory is None or auth is None or auth.mode!='signed':raise RuntimeError('browser_requires_native_signed_runtime')
    with factory() as s:
        if s.get(BrowserAuthGate,'login-start') is None:raise RuntimeError('browser_session_migration_required')
    ports=getattr(app.state,'raven_native_runtime_ports',None)
    native_settings=getattr(getattr(ports,'client',None),'_settings',None)
    validate_browser_tenant(settings,getattr(app.state,'raven_chat_settings',None),native_settings,os.getenv('RAVEN_BRIDGE_CALLBACK_URL',''))
    seal=private_bytes(settings.seal_key_file,32)
    secret=private_bytes(settings.client_secret_file,512).decode('utf-8').strip()
    repository=BrowserSessionRepository(factory,seal_key=seal,scope_hash=settings.scope_hash)
    provider=NativeOAuthClient(settings,secret)
    try:client=NativeBrowserContextClient(settings,auth)
    except BaseException:
        await provider.close();raise
    app.state.browser_auth_runtime=BrowserRuntime(settings,repository,provider,client,NativeBrowserStatusReader(app,settings.site))
    app.state.browser_auth_runtime.handoff=NativeBrowserHandoff(client,accept_job=app.state.raven_native_accept_job)
    app.state.browser_auth_runtime.library=app.state.browser_library_factory(
        NativeBrowserLibraryClient(app.state.browser_auth_runtime.handoff),client.live)

async def close_browser_auth(app):
    runtime=getattr(app.state,'browser_auth_runtime',None);app.state.browser_auth_runtime=None
    if runtime is not None:await runtime.close()
