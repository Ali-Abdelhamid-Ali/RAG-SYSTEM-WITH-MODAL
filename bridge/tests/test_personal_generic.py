"""Final-auth and DocShare fences do not grant native permissions."""
import importlib
from types import SimpleNamespace as NS
import pytest
from bridge.tests.v2_double import site as site


def test_no_managed_share_even_ignore_permissions_or_retarget(site,monkeypatch):
    g=importlib.import_module('raven_chat_bridge.personal_generic')
    monkeypatch.setattr(g.subjects,'managed',lambda kind,name:name=='managed')
    class Doc(dict):
        flags=NS(ignore_permissions=True)
        def get_doc_before_save(self):return {'share_doctype':'Raven Message','share_name':'managed'}
    with pytest.raises(PermissionError):g.docshare_guard(Doc(share_doctype='Raven Message',share_name='ordinary'))
    g.docshare_guard({'share_doctype':'Raven Message','share_name':'ordinary'})
    with pytest.raises(PermissionError):g.docshare_guard({'share_doctype':'Assistant Personal File','share_name':'private'})


def test_private_catalog_is_pure_and_reexport_has_single_source():
    from pathlib import Path
    source=Path(__file__).parents[1]/'raven_chat_bridge'
    pure=(source/'private_doctypes.py').read_text()
    import ast
    assert not any(isinstance(n,(ast.Import,ast.ImportFrom)) for n in ast.walk(ast.parse(pure)))
    imports=[node for node in ast.walk(ast.parse((source/'doctype_guard.py').read_text()))
             if isinstance(node,ast.ImportFrom) and node.module=='private_doctypes']
    assert len(imports)==1 and imports[0].level==1
    names=imports[0].names
    assert len(names)==2 and {name.name for name in names}=={'PRIVATE_DOCTYPES','is_private_doctype'}
    assert all(name.asname is None for name in names)


@pytest.mark.parametrize('user',['Administrator','student'])
def test_final_auth_blocks_private_ledger_for_any_native_actor(site,monkeypatch,user):
    g=importlib.import_module('raven_chat_bridge.personal_generic')
    monkeypatch.setattr(g.adapters,'ready',lambda:True)
    site.f.session.user=user;site.f.form_dict={'doctype':'Assistant Personal Ownership','name':'ANY'}
    with pytest.raises(PermissionError):g.auth_fence()


def test_direct_admin_current_managed_read_is_guarded(site,monkeypatch):
    g=importlib.import_module('raven_chat_bridge.personal_generic');seen=[]
    monkeypatch.setattr(g.adapters,'ready',lambda:True)
    monkeypatch.setattr(g.subjects,'require',lambda *args:seen.append(args))
    site.f.form_dict={'doctype':'Raven Message','name':'M'};site.f.session.user='Administrator'
    g.auth_fence()
    assert seen==[('Raven Message','M','read')]
    assert site.f.form_dict['debug'] is False


def test_protected_response_never_keeps_native_count_cache(site):
    g=importlib.import_module('raven_chat_bridge.personal_generic');site.f.local.personal_protected_response=True
    response=NS(headers={'Cache-Control':'private,max-age=600'})
    assert g.after_request(response).headers['Cache-Control']=='private, no-store'


def test_expanded_link_guard_runs_inside_ordinary_container(site,monkeypatch):
    g=importlib.import_module('raven_chat_bridge.personal_generic')
    field=NS(fieldname='reference',fieldtype='Link',options='Raven Message')
    monkeypatch.setattr(site.f,'get_meta',lambda kind:NS(get_link_fields=lambda:[field],get_dynamic_link_fields=lambda:[],get_table_fields=lambda:[]),raising=False)
    monkeypatch.setattr(g.subjects,'require',lambda *args:(_ for _ in ()).throw(PermissionError()))
    class Ordinary(dict):doctype='University Ordinary'
    with pytest.raises(PermissionError):g.expanded_references(Ordinary(reference='private'))


def test_rpc_delete_uses_structural_delete_guard_before_native(site,monkeypatch):
    g=importlib.import_module('raven_chat_bridge.personal_generic');seen=[]
    monkeypatch.setattr(g.adapters,'ready',lambda:True)
    monkeypatch.setattr(g.subjects,'require',lambda *args:seen.append(args))
    site.f.form_dict={'cmd':'frappe.client.delete','doctype':'Raven Channel','name':'own'}
    g.auth_fence()
    assert seen==[('Raven Channel','own','delete')]
