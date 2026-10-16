from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from tools.fastapi_modal_validation import student_feedback_probe as p


def row():
    return {'id':'a1099981-6308-485b-86da-724957d3e21d','revision':1,'rating':'like',
            'event_state':'set','supersedes':None,'status':'delivered','failure_code':None}


def test_readback_only_enum_event_without_score():
    event=row();sdk=Mock()
    sdk.read_feedback.return_value={'id':event['id'],'run_id':p.ROOT,'key':p.KEY,'value':p.value_for(event),'score':None}
    got=p.feedback_proof(sdk,event)
    assert got['score_absent'] and got['value_sha256']==p.digest(p.value_for(event))
    sdk.create_feedback.assert_not_called();sdk.create_run.assert_not_called()


@pytest.mark.parametrize('change',[{'score':0},{'run_id':'foreign'},{'value':{'revision':True}}, {'key':'rating'}])
def test_readback_wrong_binding_and_numeric_score_rejected(change):
    event=row();remote={'id':event['id'],'run_id':p.ROOT,'key':p.KEY,'value':p.value_for(event),'score':None};remote.update(change)
    sdk=Mock();sdk.read_feedback.return_value=remote
    with pytest.raises(Exception):p.feedback_proof(sdk,event)
    sdk.create_feedback.assert_not_called()


def test_route_actual_patch_payload_only(monkeypatch):
    calls=[]
    def signed(*args,**kwargs):
        calls.append((args,kwargs));return SimpleNamespace(status_code=200,json=lambda:{'status':'updated'})
    monkeypatch.setattr(p,'signed',signed)
    p.mutate(object(),'/v1/chats/chat/messages/reply/feedback',None,{'owner_user_id':'owner','channel_id':'channel'})
    assert calls[0][0][2]=={'feedback':None}
    assert calls[0][1]=={'owner':'owner','channel':'channel','method':'PATCH'}


def test_unknown_patch_outcome_has_no_retry(monkeypatch):
    signed=Mock(side_effect=TimeoutError('secret-fake'))
    monkeypatch.setattr(p,'signed',signed)
    with pytest.raises(TimeoutError):p.mutate(object(),'/route','like',{'owner_user_id':'owner','channel_id':'channel'})
    assert signed.call_count==1
