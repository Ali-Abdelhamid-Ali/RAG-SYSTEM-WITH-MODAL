"""SQLite stale results and custom link callbacks are not authority."""
import importlib
import sys
import types
import pytest
from bridge.tests.v2_double import site as site


@pytest.fixture
def search(site,monkeypatch):
    native=types.ModuleType('raven.api.search')
    class RavenSearch:
        def get_search_filters(self):return {'parent_channel_id':['own','foreign','deleted']}
        def _process_search_results(self,rows,query):return rows
    native.RavenSearch=RavenSearch
    monkeypatch.setitem(sys.modules,'raven.api.search',native)
    return importlib.import_module('raven_chat_bridge.personal_search')


def test_sqlite_channels_use_fresh_acl_and_missing_rows_are_not_grants(search,monkeypatch):
    def require(kind,name):
        if name=='foreign':raise PermissionError()
        if name=='deleted':raise search.frappe.DoesNotExistError()
    monkeypatch.setattr(search.subjects,'require',require)
    assert search.BridgePersonalRavenSearch().get_search_filters()=={'parent_channel_id':['own']}


def test_sqlite_result_id_is_typed_not_raw_native_name(search,monkeypatch):
    seen=[]
    def require(kind,name):
        seen.append((kind,name))
        if name=='foreign':raise PermissionError()
    monkeypatch.setattr(search.subjects,'require',require)
    rows=[{'doc_id':'Raven Message:own'},{'doc_id':'Raven Message:foreign'}]
    assert search.BridgePersonalRavenSearch()._process_search_results(rows,'q')==rows[:1]
    assert seen==[('Raven Message','own'),('Raven Message','foreign')]
    with pytest.raises(PermissionError):search.BridgePersonalRavenSearch()._process_search_results([{'doc_id':'File:foreign'}],'q')


def test_custom_link_callback_cannot_return_foreign_managed_document(search,monkeypatch):
    monkeypatch.setattr(search.subjects,'require',lambda kind,name:(_ for _ in ()).throw(PermissionError()) if name=='foreign' else None)
    assert search._filter('Raven Message',[['own','title'],['foreign','secret']])==[['own','title']]
    assert search._filter('Course Lesson',[['ordinary']])==[['ordinary']]
    with pytest.raises(PermissionError):search._filter('Raven Message',[{}])
