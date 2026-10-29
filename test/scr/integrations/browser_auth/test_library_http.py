"""Bearer facade tests: real session repository/ASGI, explicit library port double."""
from types import SimpleNamespace as NS
import pytest
from test.scr.integrations.browser_auth.test_http import setup,run

CASES=[('tree',{'channel_id':'own-thread'},'tree'),
('selection',{'channel_id':'own-thread','courses':[]},'selection'),
('attachments',{'channel_id':'own-thread','cursor':None},'attachments'),
('private-files',{'channel_id':'own-thread','course_ref':'course/a'},'private_files'),
('pdf',{'channel_id':'own-thread','source_message_id':'pdf-a','course_ref':'course/a'},'stage_pdf'),
('status',{'channel_id':'own-thread','job_id':'id'},'status')]

@pytest.mark.parametrize('path,body,method',CASES)
def test_library_route_uses_opaque_owner_and_fresh_context(setup,path,body,method):
    app,r,reader,refresh=setup;calls=[]
    async def port(request,**kwargs):
        calls.append(kwargs)
        assert kwargs['identity'].owner_user_id=='student-a'
        assert kwargs['context'].thread_channels==('own-thread',)
        return {'ok':True}
    r.library=NS(**{method:port})
    token=r.repository.mint_access(refresh).access_token
    async def scenario(c):
        headers={'origin':'https://campus.invalid','authorization':'Bearer '+token}
        forged=await c.post('/v1/library/'+path,headers=headers,json={**body,'owner_user_id':'student-b'})
        assert forged.status_code==422 and calls==[]
        response=await c.post('/v1/library/'+path,headers=headers,json=body)
        assert response.status_code==(202 if path=='pdf' else 200)
        assert response.json()=={'ok':True} and len(calls)==1
        reader.denied=True
        denied=await c.post('/v1/library/'+path,headers=headers,json=body)
        assert denied.status_code==401 and len(calls)==1
    run(setup,scenario)
