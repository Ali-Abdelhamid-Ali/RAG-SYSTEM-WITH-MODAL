"""Independent logical upload ownership is distinct from physical blob reuse."""
import importlib
from types import SimpleNamespace as NS
import pytest
from bridge.tests.v2_double import site as site


def mixin(site):return importlib.import_module('raven_chat_bridge.personal_files')


def test_foreign_download_candidate_false_allows_later_own_row(site,monkeypatch):
    f=mixin(site)
    class Native:
        def is_downloadable(self):return True
        def get_content(self):return b'pdf'
    class Doc(f.PersonalFileMixin,Native):
        def __init__(self,name):self.name=name
    monkeypatch.setattr(f,'provenance',lambda name:NS(native_owner=name))
    monkeypatch.setattr(f,'checked',lambda row:(_ for _ in ()).throw(PermissionError()) if row.native_owner=='foreign' else None)
    assert Doc('foreign').is_downloadable() is False
    assert Doc('own').is_downloadable() is True
    with pytest.raises(PermissionError):Doc('foreign').get_content()
    assert Doc('own').get_content()==b'pdf'


def test_identical_bytes_and_url_do_not_merge_two_verified_owners(site,monkeypatch):
    f=mixin(site);current=['A']
    bindings={name:NS(name=name,native_owner=name,ownership_version=1) for name in ('A','B')}
    monkeypatch.setattr(f.config,'personal_enabled',lambda:True)
    monkeypatch.setattr(f.o,'current',lambda:bindings[current[0]])
    monkeypatch.setattr(f.subjects,'require',lambda *args:NS(channel_id=current[0]))
    monkeypatch.setattr(f.subjects,'doc',lambda *args:NS(is_private=1,content_hash='same',file_url='/private/files/same.pdf'))
    rows={name:NS(state='active',ownership_id=name,native_owner=name,ownership_version=1,message_id=name,channel_id=name,native_file=name,content_hash='same',url_digest=f.url_digest('/private/files/same.pdf')) for name in ('A','B')}
    assert f.checked(rows['A']).native_owner=='A'
    with pytest.raises(PermissionError):f.checked(rows['B'])
    current[0]='B'
    assert f.checked(rows['B']).native_owner=='B'
    with pytest.raises(PermissionError):f.checked(rows['A'])


def test_untrusted_url_alias_is_not_fresh_upload(site,monkeypatch):
    f=mixin(site)
    assert f._admit(NS(file_url='/private/files/existing.pdf')) is False
    monkeypatch.setattr(f,'ready',lambda:True)
    monkeypatch.setattr(f.o,'current_rows',lambda *args:[{'name':'ledger'}])
    monkeypatch.setattr(f,'provenance',lambda name:None if name=='ordinary-alias' else NS())
    monkeypatch.setattr(f.subjects,'doc',lambda *args:NS(content_hash='same'))
    with pytest.raises(PermissionError):f.guard_optimization('ordinary-alias')


def test_upload_capability_is_revoked_on_exception(site,monkeypatch):
    f=mixin(site)
    monkeypatch.setattr(f.subjects,'managed',lambda *args:True)
    monkeypatch.setattr(f.subjects,'require',lambda *args:None)
    monkeypatch.setattr(f.o,'session_owner',lambda **kw:('A','R'))
    with pytest.raises(RuntimeError):
        with f.upload_scope('own'):
            cap=f._UPLOAD.get();assert cap.active
            raise RuntimeError()
    assert f._UPLOAD.get() is None and cap.active is False


def test_native_optimize_method_is_inherited_not_retired(site):
    f=mixin(site)
    assert 'optimize_file' not in vars(f.PersonalFileMixin)
