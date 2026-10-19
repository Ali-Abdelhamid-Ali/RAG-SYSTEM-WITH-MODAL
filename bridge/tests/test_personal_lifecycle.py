"""Portable capability counterexamples, NOT native lifecycle acceptance."""
import importlib
from types import SimpleNamespace

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401

UUID='0e3d5a86-76b1-4c70-81fa-0d49d2dbd03a'


def module(site):
    return importlib.import_module('raven_chat_bridge.personal_lifecycle')


class NativeBase:
    def has_permission(self,permtype='read',*,debug=False,user=None):
        return False


def document(lifecycle,**changes):
    class Doc(lifecycle.PersonalRavenUserMixin,NativeBase):
        def is_new(self):return self.new
        def as_dict(self):return {k:v for k,v in vars(self).items() if k!='new'}
    doc=Doc()
    for key,value in dict(doctype='Raven User',name=None,type='Bot',bot=UUID,user=None,
                         enabled=1,full_name='Student Assistant',first_name='Student Assistant',new=True).items():
        setattr(doc,key,value)
    for key,value in changes.items():setattr(doc,key,value)
    return doc


def cap(lifecycle,issuer=None,operation='create',baseline=None):
    return lifecycle._Capability(lifecycle._ISSUER if issuer is None else issuer,
        UUID,'student@example.test',UUID,operation,'Student Assistant',baseline or {})


def test_outside_capability_native_permission_unchanged(site):
    lifecycle=module(site)
    assert document(lifecycle).has_permission('create') is False
    assert lifecycle._CAPABILITY.get() is None


@pytest.mark.parametrize('change',[{'type':'User'},{'user':'other@example.test'},
    {'bot':'foreign'},{'enabled':0},{'full_name':'Foreign'}, {'user_image':'/private/files/x'},
    {'channel_groups':[{'channel':'foreign'}]}, {'name':'foreign'}])
def test_wrong_native_object_fields_are_never_granted(site,monkeypatch,change):
    lifecycle=module(site);monkeypatch.setattr(lifecycle,'_binding',lambda capability:None)
    token=lifecycle._CAPABILITY.set(cap(lifecycle))
    try:
        with pytest.raises(site.f.PermissionError):document(lifecycle,**change).has_permission('create')
    finally:lifecycle._CAPABILITY.reset(token)


def test_create_grant_is_exact_and_does_not_grant_other_operations(site,monkeypatch):
    lifecycle=module(site);monkeypatch.setattr(lifecycle,'_binding',lambda capability:None)
    token=lifecycle._CAPABILITY.set(cap(lifecycle))
    try:
        assert document(lifecycle).has_permission('create') is True
        assert document(lifecycle).has_permission('read') is False
        assert document(lifecycle,doctype='User').has_permission('create') is False
        assert document(lifecycle).has_permission('create',user='other@example.test') is False
    finally:lifecycle._CAPABILITY.reset(token)


def test_forged_issuer_refused_before_any_native_grant(site):
    lifecycle=module(site)
    with pytest.raises(site.f.PermissionError):lifecycle._binding(cap(lifecycle,issuer=object()))


def test_capability_reset_even_on_native_failure_and_nested_scope_denied(site,monkeypatch):
    lifecycle=module(site);monkeypatch.setattr(lifecycle,'_binding',lambda capability:None)
    binding=SimpleNamespace(assistant_id=UUID,native_owner='student@example.test',bot_id=UUID,bot_raven_user=UUID,state='pending')
    monkeypatch.setattr(lifecycle.frappe,'get_doc',lambda *a,**k:binding)
    monkeypatch.setattr(lifecycle.ownership,'session_owner',lambda **kw:('student@example.test','identity'))
    monkeypatch.setattr(lifecycle.frappe.session,'user','student@example.test')
    with pytest.raises(RuntimeError):
        with lifecycle._issued(binding,'create','Student Assistant'):
            assert lifecycle._CAPABILITY.get() is not None
            with pytest.raises(site.f.PermissionError):
                with lifecycle._issued(binding,'create','Student Assistant'):pass
            raise RuntimeError('native failure')
    assert lifecycle._CAPABILITY.get() is None
    assert document(lifecycle).has_permission('create') is False


def test_display_sync_cannot_change_non_display_fields(site,monkeypatch):
    lifecycle=module(site);monkeypatch.setattr(lifecycle,'_binding',lambda capability:None)
    doc=document(lifecycle,name=UUID,new=False)
    baseline=doc.as_dict();baseline['full_name']='Old Assistant';baseline['first_name']='Old Assistant'
    token=lifecycle._CAPABILITY.set(cap(lifecycle,operation='display-sync',baseline=baseline))
    try:
        assert doc.has_permission('write') is True
        doc.quiet_hours_nudge='malicious'
        with pytest.raises(site.f.PermissionError):doc.has_permission('write')
    finally:lifecycle._CAPABILITY.reset(token)


def test_owner_and_document_status_changes_are_not_granted(site,monkeypatch):
    lifecycle=module(site);monkeypatch.setattr(lifecycle,'_binding',lambda capability:None)
    token=lifecycle._CAPABILITY.set(cap(lifecycle))
    try:
        for changes in ({'owner':'foreign'},{'modified_by':'foreign'},{'docstatus':1}):
            with pytest.raises(site.f.PermissionError):document(lifecycle,**changes).has_permission('create')
    finally:lifecycle._CAPABILITY.reset(token)
