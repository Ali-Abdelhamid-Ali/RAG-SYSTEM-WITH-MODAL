"""B1-B3 portable graph counterexamples; no native acceptance claim."""
import copy
import importlib
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401

OWNER='student-a@example.invalid';BOT='7be6cdd8-62fb-4841-9001-b6856919997b'
ASSISTANT='ec94dc8b-02a3-48b1-a844-753b6484c660';CONV='ec7bd62d-43bb-4922-8f10-89aa4427e151'


@pytest.fixture
def graph(site,monkeypatch):
    v=importlib.import_module('raven_chat_bridge.personal_visibility')
    native_personal_enabled=v.config.personal_enabled
    # Inner topology predicate setup, not acceptance of native C3B coverage.
    monkeypatch.setattr(v.config,'personal_enabled',lambda:True)
    binding=NS(doctype=v.ownership.OWNERSHIP,name=ASSISTANT,assistant_id=ASSISTANT,native_owner=OWNER,
        student_raven_user='STUDENT',bot_id=BOT,bot_raven_user=BOT,parent_channel_id='P',
        ownership_version=1,state='active',site='university.invalid')
    record=NS(doctype=v.ownership.CONVERSATION,name=CONV,conversation_id=CONV,conversation_version=1,
        native_owner=OWNER,ownership_id=ASSISTANT,ownership_version=1,state='active',site=binding.site,
        parent_channel_id='P',root_message_id='R',channel_id='T')
    def channel(name,**kw):
        values=dict(doctype='Raven Channel',name=name,is_direct_message=0,is_thread=0,is_dm_thread=0,
            is_ai_thread=0,is_self_message=0,thread_bot=None,type='Private',workspace=None,
            dm_user_1=None,dm_user_2=None,channel_name=name)
        values.update(kw);return NS(**values)
    docs={(binding.doctype,ASSISTANT):binding,(record.doctype,CONV):record,
        ('Raven Channel','P'):channel('P',is_direct_message=1,dm_user_1='STUDENT',dm_user_2=BOT),
        ('Raven Channel','T'):channel('T',is_thread=1,is_dm_thread=1,channel_name='R'),
        ('Raven Channel','O'):channel('O',type='Public',workspace='W'),
        ('Raven Channel',BOT):channel(BOT,type='Public',workspace='W'),
        ('Raven Message','R'):NS(doctype='Raven Message',name='R',owner=OWNER,channel_id='P',is_thread=1),
        ('Raven Channel Member','M'):NS(doctype='Raven Channel Member',name='M',channel_id='P',user_id='STUDENT')}
    members=[docs[('Raven Channel Member','M')],NS(name='P2',channel_id='P',user_id=BOT),
             NS(name='T1',channel_id='T',user_id='STUDENT'),NS(name='T2',channel_id='T',user_id=BOT)]
    calls=[]
    def current(dt,filters,fieldname,**kw):
        assert kw==dict(as_dict=True,for_update=True,cache=False,limit=kw['limit'])
        calls.append((dt,dict(filters),kw['limit']))
        source=members if dt=='Raven Channel Member' else [d for (kind,_),d in docs.items() if kind==dt]
        out=[]
        for doc in source:
            matches=True
            for key,expected in filters.items():
                actual=getattr(doc,key,None)
                matches &= actual in expected[1] if isinstance(expected,list) else actual==expected
            if matches:out.append({field:getattr(doc,field,None) for field in fieldname})
        return out[:kw['limit']]
    monkeypatch.setattr(site.f.db,'get_values',current,raising=False)
    def get_doc(kind,name,**kw):
        assert kw.get('for_update') is True
        return docs[(kind,name)]
    monkeypatch.setattr(site.f,'get_doc',get_doc)
    monkeypatch.setattr(v.ownership,'session_owner',lambda **kw:(site.f.session.user,'STUDENT'))
    def checked(row,user,identity):
        if row.native_owner!=user or row.state!='active' or row.ownership_version!=1:v.ownership.deny()
        return row
    monkeypatch.setattr(v.ownership,'checked',checked)
    return NS(v=v,docs=docs,binding=binding,record=record,members=members,calls=calls,channel=channel,site=site,native_personal_enabled=native_personal_enabled)


def test_unmanaged_university_delegates_before_assistant_eligibility(graph,monkeypatch):
    g=graph
    def forbidden(**kw):raise AssertionError('unmanaged must not require assistant eligibility')
    monkeypatch.setattr(g.v.ownership,'session_owner',forbidden)
    g.site.f.session.user='teacher'
    assert g.v.guard_dm_target('ordinary-peer') is None
    assert g.v.guard_document(g.docs[('Raven Channel','O')],user='someone-else') is None
    assert g.v.guard_document(NS(doctype='Other DocType',name=BOT),user='someone-else') is None
    assert g.v.guard_document(g.docs[('Raven Channel',BOT)],user='someone-else') is None
    assert g.v.filter_users([{'name':'ordinary-peer'},{'name':BOT}])==[{'name':'ordinary-peer'}]
    member=NS(doctype='Raven Channel Member',name=None,channel_id='O',user_id='ordinary-peer')
    assert g.v.guard_member(member) is None


@pytest.mark.parametrize('state',['pending','revoked'])
def test_nonactive_mapping_is_still_managed_and_hidden(graph,state):
    g=graph;g.binding.state=state
    assert g.v.filter_users([{'name':'ordinary-peer'},{'name':BOT}])==[{'name':'ordinary-peer'}]
    with pytest.raises(g.site.f.PermissionError):g.v.guard_dm_target(BOT)
    candidate=copy.copy(g.docs[('Raven Channel','P')]);candidate.dm_user_1=None;candidate.dm_user_2=None
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(candidate)


@pytest.mark.parametrize('actor',[OWNER,'foreign-student'])
def test_candidate_personal_bot_cannot_join_public_or_unrelated_private_group(graph,actor):
    g=graph;g.site.f.session.user=actor
    member=NS(doctype='Raven Channel Member',name=None,channel_id='O',user_id=BOT)
    with pytest.raises(g.site.f.PermissionError):g.v.guard_member(member)
    g.docs[('Raven Channel','O')].type='Private'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_member(member)


@pytest.mark.parametrize('changes',[{'is_direct_message':0,'is_thread':0,'dm_user_1':None,'dm_user_2':None,'type':'Public'},
    {'workspace':'W'},{'dm_user_2':'third'},{'is_self_message':1},{'is_ai_thread':1}])
def test_persistent_parent_binding_cannot_disappear_or_change_shape(graph,changes):
    g=graph;candidate=copy.copy(g.docs[('Raven Channel','P')])
    for key,value in changes.items():setattr(candidate,key,value)
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(candidate)


@pytest.mark.parametrize('changes',[{'is_thread':0,'is_dm_thread':0,'channel_name':'foreign'},
    {'is_ai_thread':1},{'thread_bot':BOT},{'channel_name':'foreign'},{'workspace':'W'}])
def test_persistent_thread_binding_guards_candidate_even_after_markers_clear(graph,changes):
    g=graph;candidate=copy.copy(g.docs[('Raven Channel','T')])
    for key,value in changes.items():setattr(candidate,key,value)
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(candidate)


def test_registered_root_retarget_and_member_before_image_retarget_refused(graph):
    g=graph;root=copy.copy(g.docs[('Raven Message','R')]);root.channel_id='O'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(root)
    member=copy.copy(g.docs[('Raven Channel Member','M')]);member.channel_id='O';member.user_id='ordinary-peer'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_member(member)
    member.channel_id='P';member.user_id=BOT
    with pytest.raises(g.site.f.PermissionError):g.v.guard_member(member)


def test_exact_owner_pair_and_ordinary_thread_work_but_managed_actor_override_denied(graph):
    g=graph
    assert g.v.guard_document(g.docs[('Raven Channel','P')]) is None
    assert g.v.guard_document(g.docs[('Raven Channel','T')]) is None
    assert g.v.guard_member(g.docs[('Raven Channel Member','M')]) is None
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(g.docs[('Raven Channel','P')],user='foreign')
