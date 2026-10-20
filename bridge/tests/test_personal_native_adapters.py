"""Native adapter delegation and method semantics, not completeness of discovery."""
import importlib
import sys
import types
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401
from bridge.tests.test_personal_visibility_review import graph as graph  # noqa: F401
from bridge.tests.test_personal_visibility_review import BOT


def test_uninstalled_ledger_preserves_native_delegation(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters')
    monkeypatch.setattr(a,'ready',lambda:False)
    monkeypatch.setattr(a.v,'guard_document',lambda *args,**kw:pytest.fail('uninstalled guard'))
    assert a.permission(NS(doctype='Raven Channel')) is True
    assert a.channel_query()==''
    a.doc_event(NS(doctype='Raven Channel'),method='on_trash')


def test_doc_event_method_does_not_become_permission_type(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters');seen=[]
    monkeypatch.setattr(a,'ready',lambda:True)
    monkeypatch.setattr(a,'_admit',lambda *args:False)
    monkeypatch.setattr(a.v,'guard_document',lambda doc,**kw:seen.append(kw))
    a.doc_event(NS(doctype='Raven Channel'),method='before_save')
    assert seen==[{'method':'before_save'}]


def test_member_event_uses_member_topology_guard(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters');seen=[]
    monkeypatch.setattr(a,'ready',lambda:True)
    monkeypatch.setattr(a,'_admit',lambda *args:False)
    monkeypatch.setattr(a.v,'guard_member',lambda doc,**kw:seen.append(kw))
    a.doc_event(NS(doctype='Raven Channel Member'),method='on_trash')
    assert seen==[{'method':'on_trash'}]


def test_channel_filter_preserves_ordinary_rows_and_removes_denied_managed(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters')
    monkeypatch.setattr(site.f,'get_doc',lambda dt,name,**kw:NS(name=name))
    def guard(doc):
        if doc.name=='FOREIGN':raise site.f.PermissionError()
    monkeypatch.setattr(a.v,'guard_document',guard)
    ordinary={'name':'ORDINARY','native_field':7}
    assert a._channels([ordinary,{'name':'FOREIGN'}])==[ordinary]


def test_channel_filter_never_swallows_storage_failure(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters')
    monkeypatch.setattr(site.f,'get_doc',lambda *args,**kw:(_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):a._channels([{'name':'ANY'}])


def test_permission_forwards_delete_and_actor_without_granting_native_roles(site,monkeypatch):
    a=importlib.import_module('raven_chat_bridge.personal_native_adapters');seen=[]
    monkeypatch.setattr(a,'ready',lambda:True)
    monkeypatch.setattr(a,'_admit',lambda *args:False)
    monkeypatch.setattr(a.v,'guard_document',lambda doc,**kw:seen.append(kw))
    assert a.permission(NS(doctype='Raven Channel'),ptype='delete',user='OTHER') is True
    assert seen==[{'ptype':'delete','user':'OTHER'}]


@pytest.mark.parametrize('closed_by',['master_off','personal_off','coverage_false'])
@pytest.mark.parametrize('state,foreign',[('active',False),('active',True),('pending',False),('revoked',False)])
def test_closed_personal_surfaces_hide_existing_managed_rows_without_delegating(graph,monkeypatch,closed_by,state,foreign):
    """Real config predicate; graph fixture isolates native topology, not C3B acceptance."""
    g=graph;a=importlib.import_module('raven_chat_bridge.personal_native_adapters')
    c=g.v.config
    monkeypatch.setattr(c,'personal_enabled',g.native_personal_enabled)
    monkeypatch.setattr(c,'PERSONAL_NATIVE_COVERAGE_COMPLETE',closed_by!='coverage_false')
    g.site.f.conf['raven_chat_bridge_enabled']=closed_by!='master_off'
    g.site.f.conf['assistant_personal_enabled']=closed_by!='personal_off'
    assert c.personal_enabled() is False
    g.binding.state=state
    if foreign:g.site.f.session.user='foreign-student'
    monkeypatch.setattr(a,'ready',lambda:True)
    monkeypatch.setattr(g.site.f.db,'escape',lambda value:repr(value),raising=False)
    assert g.v.filter_users([{'name':BOT},{'name':'ordinary-peer'}])==[{'name':'ordinary-peer'}]
    for name in ('P','T'):
        with pytest.raises(g.site.f.PermissionError):a.permission(g.docs[('Raven Channel',name)],ptype='read')
    assert a._channels([{'name':'P'},{'name':'T'},{'name':'O'}])==[{'name':'O'}]
    for query in (a.bot_query,a.user_query,a.channel_query,a.message_query,a.member_query):
        assert 'AND (1=1)' in query()
    # Classification and mutation/delete protection remain live when disabled.
    assert a.managed(g.docs[('Raven Channel','P')]) is True
    with pytest.raises(g.site.f.PermissionError):a.doc_event(g.docs[('Raven Channel','P')],method='on_trash')
    assert a.permission(g.docs[('Raven Channel','O')],ptype='read',user='native-user') is True
    native_channel=types.ModuleType('raven.api.raven_channel')
    native_channel.get_channels=lambda **kw:[{'name':'O'},{'name':'P'}]
    native_channel.get_all_channels=lambda **kw:{'channels':[{'name':'O'}],'dm_channels':[{'name':'P'}],'native_metadata':7}
    native_users=types.ModuleType('raven.api.raven_users')
    native_users.get_list=lambda:[{'name':BOT},{'name':'ordinary-peer'}]
    monkeypatch.setitem(sys.modules,'raven.api.raven_channel',native_channel)
    monkeypatch.setitem(sys.modules,'raven.api.raven_users',native_users)
    assert a.get_channels()==[{'name':'O'}]
    assert a.get_all_channels()=={'channels':[{'name':'O'}],'dm_channels':[],'native_metadata':7}
    assert a.get_user_list()==[{'name':'ordinary-peer'}]
