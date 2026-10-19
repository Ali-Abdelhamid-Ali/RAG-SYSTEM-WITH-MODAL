"""Private factory admission, never a generic pending-row grant."""
import importlib
from contextvars import copy_context
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401


def cap(f,operation='parent-dm'):
    return f._Lease(f._ISSUER,operation,'ASSISTANT','OWNER','STUDENT','BOT',parent='P',root='ROOT',channel='ROOT' if operation=='conversation' else None)


def test_no_factory_capability_never_admits(site):
    f=importlib.import_module('raven_chat_bridge.personal_factories')
    assert f.admit(NS(doctype='Raven Channel',state='pending'),'create') is False


def test_scope_revokes_copied_context_after_exception(site,monkeypatch):
    f=importlib.import_module('raven_chat_bridge.personal_factories')
    monkeypatch.setattr(f,'_check',lambda value:None)
    binding=NS(name='A',native_owner='OWNER',student_raven_user='STUDENT',bot_raven_user='BOT')
    with pytest.raises(RuntimeError):
        with f._scope(binding,'parent-dm') as issued:
            copied=copy_context()
            raise RuntimeError()
    assert issued.active is False and f._CURRENT.get() is None
    assert copied.run(f._CURRENT.get).active is False


def test_forged_or_revoked_capability_denied(site):
    f=importlib.import_module('raven_chat_bridge.personal_factories')
    forged=cap(f);forged.issuer=object()
    with pytest.raises(site.f.PermissionError):f._check(forged)
    revoked=cap(f);revoked.active=False
    with pytest.raises(site.f.PermissionError):f._check(revoked)


def test_parent_factory_rejects_third_member_and_ai_channel(site,monkeypatch):
    f=importlib.import_module('raven_chat_bridge.personal_factories');issued=cap(f)
    monkeypatch.setattr(f,'_check',lambda value:None)
    token=f._CURRENT.set(issued)
    try:
        doc=NS(doctype='Raven Channel',name=None,channel_name='STUDENT _ FOREIGN',is_direct_message=1)
        with pytest.raises(site.f.PermissionError):f.admit(doc,'create')
        doc.channel_name='STUDENT _ BOT';doc.is_ai_thread=1
        with pytest.raises(site.f.PermissionError):f.admit(doc,'create')
    finally:f._CURRENT.reset(token)


def test_channel_capability_is_bound_to_exact_created_object(site,monkeypatch):
    f=importlib.import_module('raven_chat_bridge.personal_factories');issued=cap(f)
    monkeypatch.setattr(f,'_check',lambda value:None)
    token=f._CURRENT.set(issued)
    try:
        doc=NS(doctype='Raven Channel',name=None,channel_name='STUDENT _ BOT',is_direct_message=1)
        assert f.admit(doc,'create') is True
        clone=NS(**vars(doc))
        assert f.admit(clone,'create') is False
        assert f.admit(doc,'delete') is False
    finally:f._CURRENT.reset(token)


def test_opening_root_cannot_be_text_or_foreign_owner(site,monkeypatch):
    f=importlib.import_module('raven_chat_bridge.personal_factories')
    monkeypatch.setattr(f,'_check',lambda value:None)
    token=f._CURRENT.set(cap(f,'conversation'))
    try:
        doc=NS(doctype='Raven Message',name='ROOT',channel_id='P',message_type='System',owner='OWNER',
               text='محادثة جديدة',json={'event':f.ROOT_EVENT})
        assert f.admit(doc,'before_insert') is True
        doc.message_type='Text';assert f.admit(doc,'before_insert') is False
        doc.message_type='System';doc.owner='OTHER';assert f.admit(doc,'before_insert') is False
    finally:f._CURRENT.reset(token)
