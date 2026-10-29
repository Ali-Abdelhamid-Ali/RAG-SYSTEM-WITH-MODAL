"""An explicit native clear is distinct from absence of a saved selection."""
import asyncio
from types import SimpleNamespace as NS
import pytest
from scr.stores.browser_sessions.contracts import BrowserDenied
from test.scr.integrations.browser_auth.test_handoff import Port,envelope,OWNER,CONTEXT


def test_native_clear_reaches_shared_acceptance_as_explicit_option():
    port=Port(envelope(selection_cleared=True));calls=[]
    async def accept(payload,request,**options):
        assert payload['library_selection'] is None
        assert 'selection_cleared' not in payload
        calls.append(options)
        return NS(job_id='accepted-id',model_dump=lambda **kw:{'job_id':'accepted-id'})
    port.accept_job=accept
    result=asyncio.run(port.submit(OWNER,CONTEXT,'own-thread','source-a',1,None))
    assert result=={'job_id':'accepted-id'} and calls==[{'selection_cleared':True}]
    assert port.calls[-1][2] is True


def test_clear_cannot_be_combined_with_selection():
    port=Port(envelope(selection_cleared=True,library_selection={'course_ref':'course/'+'a'*64}))
    with pytest.raises(BrowserDenied):asyncio.run(port.submit(OWNER,CONTEXT,'own-thread','source-a',1,None))
    assert len(port.calls)==1
