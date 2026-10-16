import asyncio
from functools import wraps
from types import SimpleNamespace as NS
import pytest
from scr.integrations.browser_auth import handoff
from scr.integrations.browser_auth.context import BrowserContext
from scr.stores.browser_sessions.contracts import BrowserDenied

def run_async(fn):
    @wraps(fn)
    def wrapped(*args,**kwargs):return asyncio.run(fn(*args,**kwargs))
    return wrapped

OWNER=NS(owner_user_id='synthetic-student@example.invalid')
CONTEXT=BrowserContext('own-parent',('own-thread',))
BOUND={'owner_user_id':OWNER.owner_user_id,'channel_id':'own-thread','question_message_id':'source-a','source_revision':1}
class Port(handoff.NativeBrowserHandoff):
    def __init__(self, envelope):self.envelope=envelope;self.calls=[];self.accept_job=None
    async def _call(self, method, payload, *, write=False):
        self.calls.append((method,payload,write))
        if write:return {'schema_version':1,'job_id':'accepted-id'}
        return self.envelope

def envelope(**changes):
    return {'schema_version':1,**BOUND,'question':'trusted native text','library_selection':None,'selection_cleared':False,'image_attachment_id':None,**changes}

@run_async
async def test_foreign_channel_denied_before_native_or_acceptance():
    port=Port(envelope())
    with pytest.raises(BrowserDenied):await port.submit(OWNER,CONTEXT,'foreign-thread','source-a',1,None)
    assert port.calls==[]

@run_async
@pytest.mark.parametrize('change',[{'owner_user_id':'foreign@example.invalid'},{'source_revision':2},{'channel_id':'foreign-thread'},{'question_message_id':'foreign-source'},{'schema_version':True}])
async def test_envelope_exact_binding_before_acceptance(change,monkeypatch):
    async def forbidden(*args):pytest.fail('unverified envelope accepted')
    port=Port(envelope(**change));port.accept_job=forbidden
    with pytest.raises(BrowserDenied):await port.submit(OWNER,CONTEXT,'own-thread','source-a',1,None)
    assert len(port.calls)==1

@run_async
async def test_saved_selection_and_image_are_native_and_ack_is_after_durable_acceptance(monkeypatch):
    calls=[]
    selection={'course_ref':'course/'+'a'*64,'chapter_refs':[],'lesson_refs':[],'private_resource_ids':[]}
    port=Port(envelope(library_selection=selection,image_attachment_id='native-image'))
    async def accept(payload,request):
        assert len(port.calls)==1
        assert payload['owner_user_id']==OWNER.owner_user_id
        assert payload['question']=='trusted native text'
        assert payload['library_selection']['course_ref']==selection['course_ref']
        assert payload['image_attachment_id']=='native-image'
        calls.append('durable')
        return NS(job_id='accepted-id',model_dump=lambda **kw:{'job_id':'accepted-id'})
    port.accept_job=accept
    assert await port.submit(OWNER,CONTEXT,'own-thread','source-a',1,None)=={'job_id':'accepted-id'}
    assert calls==['durable'] and port.calls[1]==('acknowledge_browser_acceptance',{**BOUND,'job_id':'accepted-id'},True)

@run_async
async def test_failed_acceptance_does_not_ack(monkeypatch):
    async def fail(*args):raise RuntimeError('owned acceptance failed')
    port=Port(envelope());port.accept_job=fail
    with pytest.raises(RuntimeError):await port.submit(OWNER,CONTEXT,'own-thread','source-a',1,None)
    assert len(port.calls)==1

@run_async
@pytest.mark.parametrize('items,cursor',[([{'question_message_id':'x','source_revision':1}]*33,None),([{'question_message_id':'x','source_revision':1}], 'x'),([{'question_message_id':'x','source_revision':True}],None)])
async def test_pending_invalid_bounds(items,cursor):
    port=Port({'schema_version':1,'owner_user_id':OWNER.owner_user_id,'channel_id':'own-thread','items':items,'next_cursor':cursor})
    with pytest.raises(BrowserDenied):await port.pending(OWNER,CONTEXT,'own-thread',None)

@run_async
async def test_pending_returns_metadata_only():
    items=[{'question_message_id':'source-a','source_revision':1}]
    port=Port({'schema_version':1,'owner_user_id':OWNER.owner_user_id,'channel_id':'own-thread','items':items,'next_cursor':None})
    assert await port.pending(OWNER,CONTEXT,'own-thread',None)=={'items':items,'next_cursor':None}
