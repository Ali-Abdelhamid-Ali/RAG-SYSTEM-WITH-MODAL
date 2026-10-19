"""D1-D2 portable native-shape delegation/invariant tests, not live ACL proof."""
import copy
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401
from bridge.tests.test_personal_visibility_review import graph as graph  # noqa: F401
from bridge.tests.test_personal_visibility_review import BOT,OWNER


def nested(g,name,parent):
    root='root-'+name
    g.docs[('Raven Message',root)]=NS(doctype='Raven Message',name=root,channel_id=parent,owner='native-user',is_thread=1)
    parent_doc=g.docs.get(('Raven Channel',parent))
    channel=g.channel(name,is_thread=1,is_dm_thread=0,channel_name=root,workspace=getattr(parent_doc,'workspace',None))
    g.docs[('Raven Channel',name)]=channel
    return channel


def test_deep_unmanaged_native_threads_do_not_acquire_helper_depth_policy(graph,monkeypatch):
    g=graph
    def forbidden(**kwargs):raise AssertionError('unmanaged must delegate without assistant authority')
    monkeypatch.setattr(g.v.ownership,'session_owner',forbidden)
    parent='O'
    for index in range(12):
        channel=nested(g,'native-'+str(index),parent);parent=channel.name
    assert g.v.guard_document(channel,user='native-other-user') is None
    message=NS(doctype='Raven Message',name='deep-reply',channel_id=parent,owner='teacher',is_thread=0)
    member=NS(doctype='Raven Channel Member',name=None,channel_id=parent,user_id='ordinary-peer')
    assert g.v.guard_document(message,user='native-other-user') is None
    assert g.v.guard_member(member) is None


def test_unmanaged_cycle_stays_finite_and_is_never_a_helper_grant(graph,monkeypatch):
    g=graph
    def forbidden(**kwargs):raise AssertionError('assistant must not grant cyclic native graph')
    monkeypatch.setattr(g.v.ownership,'session_owner',forbidden)
    channel=nested(g,'cycle','cycle')
    # None is native delegation, not True or an authorization decision. Native
    # cycle handling remains native; C3 neither recurses nor grants access.
    assert g.v.guard_document(channel,user='other') is None
    assert g.v.classify(channel)==(set(),set())


def test_direct_managed_parent_rejects_unregistered_nested_topology(graph):
    g=graph;channel=nested(g,'new-thread','T')
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(channel)
    g.site.f.session.user='foreign-student'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(channel)
    reply=NS(doctype='Raven Message',name='nested-reply',channel_id=channel.name,owner='foreign-student',is_thread=0)
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(reply)


def test_deeper_foreign_ancestry_is_native_delegation_not_silent_helper_allow(graph):
    g=graph;g.site.f.session.user='foreign-student'
    first=nested(g,'first-unregistered','T')
    second=nested(g,'second-unregistered',first.name)
    assert g.v.guard_document(second) is None
    # At the native direct-parent permission boundary the persistent personal
    # relation is encountered and denied. This is NOT a live Socket/ACL proof.
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(first)


@pytest.mark.parametrize('kind,name',[
    ('Raven Bot',BOT),('Raven User',BOT),('Raven Channel','P'),('Raven Channel','T'),
    ('Raven Channel Member','M'),('Raven Message','R')])
@pytest.mark.parametrize('surface',['ptype','on_trash','before_delete'])
def test_generic_structural_delete_refused_without_native_or_ledger_mutation(graph,kind,name,surface):
    g=graph
    if kind=='Raven Bot':
        g.docs[(kind,name)]=NS(doctype=kind,name=name,bot_name=BOT,is_ai_bot=0)
    if kind=='Raven User':
        g.docs[(kind,name)]=NS(doctype=kind,name=name,bot=BOT,type='Bot',user=None,enabled=1)
    before_binding=copy.copy(vars(g.binding));before_members=copy.deepcopy(g.members)
    doc=g.docs[(kind,name)]
    with pytest.raises(g.site.f.PermissionError):
        if surface=='ptype':g.v.guard_document(doc,ptype='delete')
        elif kind=='Raven Channel Member':g.v.guard_member(doc,method=surface)
        else:g.v.guard_document(doc,method=surface)
    assert vars(g.binding)==before_binding
    assert [vars(m) for m in g.members]==[vars(m) for m in before_members]
    assert g.site.trace==[]
    assert g.v.guard_document(g.docs[('Raven Channel','P')]) is None


def test_unmanaged_leave_delete_and_nonstructural_reply_keep_native_delegation(graph,monkeypatch):
    g=graph;member=NS(doctype='Raven Channel Member',name=None,channel_id='O',user_id='ordinary-peer')
    assert g.v.guard_member(member,method='on_trash') is None
    assert g.v.guard_document(g.docs[('Raven Channel','O')],ptype='delete',user='other') is None
    reply=NS(doctype='Raven Message',name='ordinary-reply',channel_id='T',owner=OWNER,is_thread=0)
    assert g.v.guard_document(reply,ptype='delete') is None


def test_stripped_managed_parent_still_cannot_be_deleted(graph):
    g=graph;candidate=copy.copy(g.docs[('Raven Channel','P')])
    candidate.dm_user_1=None;candidate.dm_user_2=None;candidate.is_direct_message=0;candidate.type='Public'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(candidate,ptype='delete')


def test_cycle_through_persistent_managed_root_is_refused_without_recursion(graph):
    g=graph;g.docs[('Raven Message','R')].channel_id='T'
    with pytest.raises(g.site.f.PermissionError):g.v.guard_document(g.docs[('Raven Channel','T')])
