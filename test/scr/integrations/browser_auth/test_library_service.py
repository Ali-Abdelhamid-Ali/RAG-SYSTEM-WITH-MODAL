"""Own private library jobs remain isolated even with valid shared enrollment."""
import asyncio
from types import SimpleNamespace as NS
import pytest
from fastapi import HTTPException
from scr.integrations.library_browser import BrowserLibraryService
from scr.integrations.browser_auth.context import BrowserContext
from scr.integrations.library_api import LibraryApiService,MANUAL_UPLOAD_STATE
from scr.stores.library.contracts import LibraryActor
from test.scr.integrations.test_library_api import runtime, _epoch

CONTEXT=BrowserContext('parent',('thread',))

def test_other_enrolled_owner_cannot_read_private_upload_status(runtime,monkeypatch):
    async def same_thread(function,*args,**kwargs):return function(*args,**kwargs)
    monkeypatch.setattr('scr.integrations.library_browser.run_in_threadpool',same_thread)
    a=LibraryActor('student',frozenset(),frozenset({'course/hash'}), identity_epoch=_epoch('student'))
    accepted=LibraryApiService(runtime).stage_file(actor=a,scope='private',course_ref='course/hash',chapter_ref=None,
        title=None,filename='private.txt',content_type='text/plain',content=b'private',idempotency_key='private-browser-a')
    service=BrowserLibraryService(None,None)
    async def actor(request,owner):return NS(runtime=runtime,actor=LibraryActor(owner,frozenset(),frozenset({'course/hash'}), identity_epoch=_epoch(owner)))
    monkeypatch.setattr(service,'_actor',actor)
    async def scenario():
        own=await service.status(None,identity=NS(owner_user_id='student'),context=CONTEXT,channel='thread',job=str(accepted.job_id))
        assert own['status']=='pending'
        with pytest.raises(HTTPException) as denied:
            await service.status(None,identity=NS(owner_user_id='moderator'),context=CONTEXT,channel='thread',job=str(accepted.job_id))
        assert denied.value.status_code==403
    asyncio.run(scenario())


def test_revoked_course_refuses_native_pdf_bytes_before_stage(runtime,monkeypatch):
    class Port:
        async def read_pdf(self,*args):pytest.fail('revoked course fetched PDF')
    service=BrowserLibraryService(Port(),None)
    async def actor(request,owner):return NS(runtime=runtime,actor=LibraryActor(owner,frozenset(),frozenset({'other'})))
    monkeypatch.setattr(service,'_actor',actor)
    request=NS(app=NS(state=NS(**{MANUAL_UPLOAD_STATE:True})))
    async def scenario():
        with pytest.raises(HTTPException) as denied:
            await service.stage_pdf(request,identity=NS(owner_user_id='student'),context=CONTEXT,channel='thread',source='pdf-a',course='course/hash')
        assert denied.value.status_code==403
    asyncio.run(scenario())


def test_the_catalogue_tree_bound_is_the_management_setting_not_a_literal():
    """D4: ``RAVEN_LIBRARY_CATALOG_MAX_COURSES`` (management settings) bounds the tree."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[4] / "scr/integrations/library_browser.py").read_text(encoding="utf-8")
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
             and any(isinstance(arg, ast.Attribute) and arg.attr == "list_tree_for_actor" for arg in node.args)]
    assert calls, "the tree route no longer lists through list_tree_for_actor"
    assert all(keyword.arg != "max_courses" for call in calls for keyword in call.keywords)
