"""C3A session/feature boundaries; portable evidence, not native acceptance."""
import importlib
from types import SimpleNamespace as NS

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401


def test_personal_master_flag_cannot_open_missing_implementation(site,monkeypatch):
    c=importlib.import_module('raven_chat_bridge.config')
    monkeypatch.setattr(c,'PERSONAL_NATIVE_COVERAGE_COMPLETE',False)
    site.f.conf.update(assistant_personal_enabled=1,raven_chat_bridge_enabled=1)
    assert c.personal_configured() is True
    assert c.personal_enabled() is False
    e=importlib.import_module('raven_chat_bridge.personal_entry')
    with pytest.raises(site.f.PermissionError):e.open_assistant()


@pytest.mark.parametrize('allowed',[[],['OTHER']])
def test_optional_personal_pilot_is_independent_and_restrictive(site,allowed):
    c=importlib.import_module('raven_chat_bridge.config')
    site.f.conf['assistant_personal_pilot_principals']=allowed
    with pytest.raises(site.f.PermissionError):c.personal_principal('STUDENT')


@pytest.mark.parametrize('allowed',['STUDENT',[1],['STUDENT','STUDENT'],None])
def test_malformed_personal_pilot_never_becomes_unrestricted(site,allowed):
    c=importlib.import_module('raven_chat_bridge.config')
    site.f.conf['assistant_personal_pilot_principals']=allowed
    with pytest.raises(site.f.ValidationError):c.personal_principal('STUDENT')


def test_absent_personal_pilot_does_not_consult_legacy_a0_pilot(site,monkeypatch):
    c=importlib.import_module('raven_chat_bridge.config')
    site.f.conf.pop('assistant_personal_pilot_principals',None)
    monkeypatch.setattr(c,'allowed_principal',lambda user:pytest.fail('A0 policy consulted'))
    c.personal_principal('STUDENT')


def test_foreign_assistant_cannot_create_or_list_conversations(site,monkeypatch):
    e=importlib.import_module('raven_chat_bridge.personal_entry')
    monkeypatch.setattr(e,'_begin',lambda:None)
    monkeypatch.setattr(e.o,'current',lambda **kw:NS(assistant_id='OWN'))
    for call in (lambda:e.new_conversation('FOREIGN','unused'),lambda:e.list_conversations('FOREIGN')):
        with pytest.raises(site.f.PermissionError):call()


@pytest.mark.parametrize('limit',[True,0,51,'20'])
def test_conversation_list_limit_is_strict_before_query(site,monkeypatch,limit):
    e=importlib.import_module('raven_chat_bridge.personal_entry')
    monkeypatch.setattr(e,'_begin',lambda:None)
    monkeypatch.setattr(e.o,'current',lambda **kw:NS(assistant_id='OWN'))
    with pytest.raises(site.f.PermissionError):e.list_conversations('OWN',limit=limit)


def test_native_deeplink_encodes_ids_instead_of_accepting_url(site):
    e=importlib.import_module('raven_chat_bridge.personal_entry')
    assert e._path(NS(parent_channel_id='parent/a'),NS(channel_id='root?x'))=='/raven/dm-channel/parent%2Fa/thread/root%3Fx'


def test_implemented_guards_do_not_enable_runtime_master_by_default(site):
    c=importlib.import_module('raven_chat_bridge.config')
    assert c.PERSONAL_NATIVE_COVERAGE_COMPLETE is True
    assert 'assistant_personal_enabled' not in site.f.conf
    assert c.personal_enabled() is False
