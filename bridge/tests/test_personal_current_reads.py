"""B4 current-read API counterexamples; no native MVCC acceptance claim."""
import importlib
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401

UUID='ec94dc8b-02a3-48b1-a844-753b6484c660'


def test_student_identity_uses_current_disabled_state_not_stale_get_all(site,monkeypatch):
    o=importlib.import_module('raven_chat_bridge.personal_ownership');calls=[]
    monkeypatch.setattr(o.provisioning,'require_student_eligibility',lambda user:None)
    monkeypatch.setattr(o.config,'allowed_principal',lambda user:None)
    monkeypatch.setattr(site.f,'get_all',lambda *a,**k:[{'name':'STUDENT','type':'User','enabled':1}])
    def current(dt,**kw):
        calls.append(kw)
        if dt=='User':return [{'enabled':1,'user_type':'Website User'}]
        if dt=='Has Role':return [{'role':'LMS Student'}]
        return [{'name':'STUDENT','type':'User','enabled':0}]
    monkeypatch.setattr(site.f.db,'get_values',current,raising=False)
    with pytest.raises(site.f.PermissionError):o.session_owner()
    assert all(call['for_update'] is True and call['cache'] is False for call in calls)
    assert calls[-1]['limit']==2


def test_current_binding_reload_locks_even_in_read_mode(site,monkeypatch):
    o=importlib.import_module('raven_chat_bridge.personal_ownership');seen=[]
    monkeypatch.setattr(o,'session_owner',lambda **kw:('owner','STUDENT'))
    monkeypatch.setattr(o,'one',lambda *a,**kw:{'name':UUID})
    record=NS(state='revoked')
    monkeypatch.setattr(site.f,'get_doc',lambda *a,**kw:(seen.append(kw) or record))
    def checked(binding,*args):
        assert binding.state=='revoked';o.deny()
    monkeypatch.setattr(o,'checked',checked)
    with pytest.raises(site.f.PermissionError):o.current(lock=False)
    assert seen==[{'for_update':True}]


def test_resolve_conversation_reload_locks_in_read_mode(site,monkeypatch):
    c=importlib.import_module('raven_chat_bridge.personal_conversations');seen=[]
    monkeypatch.setattr(c.ownership,'current',lambda **kw:NS(name='owner'))
    monkeypatch.setattr(site.f,'get_doc',lambda *a,**kw:(seen.append(kw) or NS(state='revoked')))
    monkeypatch.setattr(c,'validate',lambda *a:c.ownership.deny())
    with pytest.raises(site.f.PermissionError):c.resolve(UUID,mutation=False)
    assert seen==[{'for_update':True}]


def test_parent_and_member_graph_use_current_state_and_caps(site,monkeypatch):
    c=importlib.import_module('raven_chat_bridge.personal_conversations');calls=[]
    binding=NS(student_raven_user='STUDENT',bot_raven_user='BOT')
    monkeypatch.setattr(site.f,'get_all',lambda *a,**kw:[{'user_id':'STUDENT'},{'user_id':'BOT'}])
    def current(dt,**kw):
        calls.append((dt,kw))
        if dt=='Raven Channel':return [{'name':'P'}]
        return [{'user_id':'STUDENT'},{'user_id':'BOT'},{'user_id':'third'}]
    monkeypatch.setattr(site.f.db,'get_values',current,raising=False)
    monkeypatch.setattr(site.f,'get_doc',lambda *a,**kw:NS(name='P',is_direct_message=1,is_thread=0,
                        type='Private',dm_user_1='STUDENT',dm_user_2='BOT'))
    with pytest.raises(site.f.PermissionError):c.parent(binding)
    assert [kw['limit'] for _,kw in calls]==[2,3]
    assert all(kw['for_update'] is True and kw['cache'] is False for _,kw in calls)
    monkeypatch.setattr(site.f.db,'get_values',lambda *a,**kw:[{'name':'P'},{'name':'AMBIGUOUS'}])
    with pytest.raises(site.f.PermissionError):c.parent(binding)


@pytest.mark.parametrize('account,roles',[({'enabled':0,'user_type':'Website User'},['LMS Student']),
    ({'enabled':1,'user_type':'System User'},['LMS Student']),
    ({'enabled':1,'user_type':'Website User'},['LMS Student','Instructor']),
    ({'enabled':1,'user_type':'Website User'},[])])
def test_current_user_and_roles_override_any_stale_legacy_positive(site,monkeypatch,account,roles):
    o=importlib.import_module('raven_chat_bridge.personal_ownership')
    monkeypatch.setattr(o.config,'allowed_principal',lambda user:None)
    monkeypatch.setattr(o.provisioning,'require_student_eligibility',lambda user:None)
    def current(dt,**kw):
        assert kw['for_update'] is True and kw['cache'] is False
        if dt=='User':return [account]
        if dt=='Has Role':return [{'role':role} for role in roles]
        return [{'name':'STUDENT','type':'User','enabled':1}]
    monkeypatch.setattr(site.f.db,'get_values',current,raising=False)
    with pytest.raises(site.f.PermissionError):o.session_owner()
