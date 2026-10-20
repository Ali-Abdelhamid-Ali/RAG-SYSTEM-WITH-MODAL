"""References are checked before native quoting, including ordinary containers."""
import importlib
from types import SimpleNamespace as NS
import pytest
from bridge.tests.v2_double import site as site


def test_foreign_reply_forward_is_rejected_before_erased_reference(site,monkeypatch):
    m=importlib.import_module('raven_chat_bridge.personal_messages')
    monkeypatch.setattr(m.subjects,'managed',lambda kind,name:name=='private')
    with pytest.raises(PermissionError):m.preflight({'forwarded_message':{'is_reply':1,'linked_message':'private'}})
    m.preflight({'forwarded_message':{'is_reply':1,'linked_message':'ordinary'}})


def test_pin_inside_ordinary_container_requires_exact_message_relation(site,monkeypatch):
    m=importlib.import_module('raven_chat_bridge.personal_messages');seen=[]
    monkeypatch.setattr(m.subjects,'reference',lambda *args:seen.append(args))
    m.pins(NS(name='ordinary',pinned_messages=[{'message_id':'private'}]))
    assert seen==[('Raven Message','private','ordinary')]


def test_current_typed_lookup_is_locked_and_bound(site,monkeypatch):
    s=importlib.import_module('raven_chat_bridge.personal_subjects');seen=[]
    monkeypatch.setattr(site.f,'get_doc',lambda *args,**kw:seen.append((args,kw)))
    s.doc('Raven Message','M')
    assert seen==[(('Raven Message','M'),{'for_update':True})]
    with pytest.raises(PermissionError):s.doc('Raven Message','x'*141)


def test_stale_reference_before_image_cannot_be_cleared(site,monkeypatch):
    s=importlib.import_module('raven_chat_bridge.personal_subjects')
    monkeypatch.setattr(s,'reference',lambda *args:None)
    monkeypatch.setattr(s,'managed',lambda kind,name:name=='private')
    class Doc(dict):
        doctype='Raven Mention'
        def get_doc_before_save(self):return {'parent':'private'}
    with pytest.raises(PermissionError):s.guard_reference_document(Doc(parent='ordinary'))
