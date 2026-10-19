"""Fresh packet principal and after-commit owner publication constraints."""
import importlib
from types import SimpleNamespace as NS
import pytest
from bridge.tests.v2_double import site as site


def test_packet_checks_socket_native_principal_and_current_binding(site,monkeypatch):
    r=importlib.import_module('raven_chat_bridge.personal_realtime')
    monkeypatch.setattr(r.subjects,'managed',lambda *args:True)
    monkeypatch.setattr(r.subjects,'require',lambda *args:(_ for _ in ()).throw(PermissionError()))
    with pytest.raises(PermissionError):r.check_packet('doc_open','Raven Message','M',socket_user='foreign')
    assert r.check_packet('doc_open','Raven Message','M',socket_user=site.f.session.user)=={'managed':True,'allowed':False}
    assert r.check_packet('doctype_subscribe','Assistant Personal File',socket_user=site.f.session.user)=={'managed':True,'allowed':False}


def test_outbound_rechecks_after_commit_and_never_uses_native_global_room(site,monkeypatch):
    r=importlib.import_module('raven_chat_bridge.personal_realtime');callbacks=[];emits=[]
    site.f.db.after_commit=NS(add=callbacks.append)
    monkeypatch.setattr(site.f,'publish_realtime',lambda *args,**kw:emits.append((args,kw)),raising=False)
    monkeypatch.setattr(r.subjects,'doc',lambda *args:NS())
    monkeypatch.setattr(r,'owner',lambda doc:'owner')
    r.publish(NS(doctype='Raven Message',name='M',channel_id='C'),'thread_reply',{'id':'M'},doctype='Raven User',room='global')
    assert not emits
    callbacks.pop()()
    assert emits==[(('thread_reply',{'id':'M'}),{'user':'owner'})]
    r.publish(NS(doctype='Raven Channel',name='C'),'channel_list_updated')
    monkeypatch.setattr(r,'owner',lambda doc:(_ for _ in ()).throw(PermissionError()))
    callbacks.pop()()
    assert len(emits)==1


@pytest.mark.parametrize('name',['PersonalChannelMixin','PersonalMemberMixin','PersonalBotMixin'])
def test_structural_delete_guard_precedes_native_controller_side_effects(site,monkeypatch,name):
    r=importlib.import_module('raven_chat_bridge.personal_realtime');seen=[]
    class Native:
        def on_trash(self):seen.append('native')
    cls=type('TestDoc',(getattr(r,name),Native),{})
    monkeypatch.setattr(r,'managed',lambda doc:True)
    with pytest.raises(PermissionError):cls().on_trash()
    assert seen==[]
    monkeypatch.setattr(r,'managed',lambda doc:False)
    cls().on_trash();assert seen==['native']
