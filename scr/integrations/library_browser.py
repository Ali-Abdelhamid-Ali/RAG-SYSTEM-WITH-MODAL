"""Library application services behind the authenticated own-assistant facade.

Identity/context are injected by composition. This module issues no browser
credentials and imports no browser transport or Raven UI implementation.
"""
from hashlib import sha256
import json
from uuid import UUID
import anyio
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from scr.DB.schemas.native_library import NativeLibraryCourseSelection
from scr.integrations.library_api import (
    LibraryApiService, MANUAL_UPLOAD_STATE, library_error_http,
    resolve_library_actor_for_owner,
)
from scr.integrations.library_access import LibraryIdentityDenied
from scr.stores.library.contracts import LibraryAccessDenied, LibraryNotFound


def _channel(context, channel):
    if type(channel)is not str or channel not in {context.parent_channel,*context.thread_channels}:
        raise HTTPException(403,'assistant_channel_denied')

def _uuid(value):
    try:key=UUID(value)
    except (ValueError,TypeError,AttributeError):raise HTTPException(422,'invalid_library_id') from None
    if str(key)!=value:raise HTTPException(422,'invalid_library_id')
    return key

class BrowserLibraryService:
    def __init__(self, native_port, live_context):
        self.native=native_port;self.live_context=live_context
    async def _actor(self, request, owner):
        return await resolve_library_actor_for_owner(request,owner_user_id=owner,fresh_identity=True)
    async def tree(self, request, *, identity, context, channel):
        _channel(context,channel)
        resolved=await self._actor(request,identity.owner_user_id)
        service=LibraryApiService(resolved.runtime)
        # D4: the course bound is ``RAVEN_LIBRARY_CATALOG_MAX_COURSES`` (the
        # management service's typed setting), never a literal here.
        try:nodes=await run_in_threadpool(service.management.list_tree_for_actor,actor=resolved.actor)
        except Exception as error:raise library_error_http(error) from error
        if len(nodes)>2048:raise HTTPException(409,'library_tree_bound')
        preference=await self.native.preference(identity.owner_user_id,channel)
        unavailable=False
        if preference:
            try:
                entries=tuple(NativeLibraryCourseSelection.from_values(**row) for row in preference)
                await run_in_threadpool(service.management.validate_native_raven_multi_selection,
                    actor=resolved.actor,course_selections=entries)
            except (ValueError, TypeError, LibraryAccessDenied, LibraryNotFound):
                # Do not expose stale foreign-course refs as current grants or
                # silently clear the source preference. The UI must explicitly
                # select or clear it; acceptance independently refuses it.
                preference=None;unavailable=True
            except Exception as error:
                raise library_error_http(error) from error
        return {'preference':preference,'selection_unavailable':unavailable,'items':[{'id':str(n.id),'parent_id':str(n.parent_id) if n.parent_id else None,
            'kind':n.kind,'ref':n.local_alias,'course_ref':n.course_ref,'title':n.display_title or n.title} for n in nodes],
            'private_upload_enabled':getattr(request.app.state,MANUAL_UPLOAD_STATE,False)is True}
    async def selection(self, request, *, identity, context, channel, courses):
        _channel(context,channel)
        if type(courses)is not list or len(courses)>8:raise HTTPException(422,'invalid_library_selection')
        resolved=await self._actor(request,identity.owner_user_id)
        validated=[]
        try:
            for row in courses:
                if type(row)is not dict or not {'course_ref','chapter_refs','private_resource_ids'}<=set(row) or set(row)-{'course_ref','chapter_refs','lesson_refs','private_resource_ids'}:
                    raise ValueError('invalid course entry')
                if any(type(row.get(key,[]))is not list for key in ('chapter_refs','lesson_refs','private_resource_ids')):
                    raise ValueError('invalid source list')
                validated.append(NativeLibraryCourseSelection.from_values(**row))
            if len({v.course_ref for v in validated})!=len(validated):raise ValueError('duplicate course')
            if validated:
                service=LibraryApiService(resolved.runtime)
                frozen=await run_in_threadpool(service.management.validate_native_raven_multi_selection,
                    actor=resolved.actor,course_selections=tuple(validated))
                canonical=[entry.canonical_payload for entry in frozen.course_entries]
            else:canonical=[]
        except (TypeError,ValueError):raise HTTPException(422,'invalid_library_selection') from None
        except Exception as error:raise library_error_http(error) from error
        # Recheck native channel ACL at the signed RESULT_WRITE receiver too.
        await self.native.save_selection(identity.owner_user_id,channel,canonical)
        return {'saved':True,'courses':canonical}
    async def attachments(self, request, *, identity, context, channel, cursor):
        _channel(context,channel)
        await self._actor(request,identity.owner_user_id)
        return await self.native.attachments(identity.owner_user_id,channel,cursor)
    async def private_files(self, request, *, identity, context, channel, course):
        _channel(context,channel)
        resolved=await self._actor(request,identity.owner_user_id)
        if not resolved.actor.permits_course(course):raise HTTPException(403,'course_denied')
        service=LibraryApiService(resolved.runtime)
        try:page=await run_in_threadpool(service.list_private_resources_page,actor=resolved.actor,course_ref=course,cursor=None,limit=50)
        except Exception as error:raise library_error_http(error) from error
        # Explicit overflow: this small selector never hides a next page.
        if page.next_cursor is not None:raise HTTPException(409,'private_file_selector_bound')
        return {'items':[{'resource_id':str(row.resource_id),'title':row.title,'status':row.state} for row in page.items]}
    async def stage_pdf(self, request, *, identity, context, channel, source, course):
        _channel(context,channel)
        if getattr(request.app.state,MANUAL_UPLOAD_STATE,False)is not True:
            raise HTTPException(503,'manual_upload_disabled')
        resolved=await self._actor(request,identity.owner_user_id)
        if not resolved.actor.permits_course(course):raise HTTPException(403,'course_denied')
        pdf=await self.native.read_pdf(identity.owner_user_id,channel,source)
        # Scope is server derived; changing bytes changes this explicit upload
        # request, while replay of the same attachment never re-indexes it.
        key='native-pdf-'+sha256(json.dumps([identity.owner_user_id,channel,source,course,pdf.digest],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        def authorize_before_stage():
            try:
                current=anyio.from_thread.run(self.live_context,identity)
                _channel(current,channel)
                actor=resolved.runtime.identity_resolver.resolve_fresh(owner_user_id=identity.owner_user_id)
            except (PermissionError,LibraryIdentityDenied):raise LibraryAccessDenied('private upload access changed') from None
            if actor.owner_user_id!=identity.owner_user_id or not actor.permits_course(course):
                raise LibraryAccessDenied('private upload course access changed')
            return actor
        service=LibraryApiService(resolved.runtime)
        try:
            accepted=await run_in_threadpool(service.stage_file,actor=resolved.actor,scope='private',course_ref=course,
                chapter_ref=None,title=pdf.filename,filename=pdf.filename,content_type='application/pdf',
                content=pdf.content,idempotency_key=key,authorize_before_stage=authorize_before_stage)
        except HTTPException:raise
        except Exception as error:raise library_error_http(error) from error
        return {'job_id':str(accepted.job_id),'resource_id':str(accepted.resource_id),'version_id':str(accepted.version_id),'status':accepted.status}
    async def status(self, request, *, identity, context, channel, job):
        _channel(context,channel)
        resolved=await self._actor(request,identity.owner_user_id)
        service=LibraryApiService(resolved.runtime)
        try:
            value=await run_in_threadpool(service.management.job_status,actor=resolved.actor,job_id=_uuid(job))
            resource=await run_in_threadpool(service.management.get_resource_metadata,actor=resolved.actor,resource_id=value.resource_id)
            if resource.scope!='private' or resource.owner_user_id!=identity.owner_user_id or not resolved.actor.permits_course(resource.course_ref):
                raise LibraryAccessDenied('private job is unavailable')
        except HTTPException:raise
        except Exception as error:raise library_error_http(error) from error
        return {'job_id':str(value.id),'resource_id':str(value.resource_id),'status':value.state}
