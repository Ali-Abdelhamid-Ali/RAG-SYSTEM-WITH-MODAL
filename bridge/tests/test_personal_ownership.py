"""Portable validation tests; no claims about native hooks/indexes/socket isolation."""
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from bridge.tests.v2_double import site as site  # noqa: F401

UUID='0e3d5a86-76b1-4c70-81fa-0d49d2dbd03a'


def test_display_is_human_readable_and_does_not_change_identifier(site):
    module=importlib.import_module('raven_chat_bridge.personal_ownership')
    assert module.display_name('  Student\n Name  ')=='Student Name Assistant'
    assert module.identifier(UUID)==UUID
    with pytest.raises(site.f.PermissionError):module.identifier('student@example.test')


@pytest.mark.parametrize('members',[[],['student'],['student','bot','third'],['student','student']])
def test_conversation_member_pair_is_exact(site,monkeypatch,members):
    module=importlib.import_module('raven_chat_bridge.personal_conversations')
    monkeypatch.setattr(module.ownership,'current_rows',lambda *a,**k:[{'user_id':x} for x in members])
    with pytest.raises(site.f.PermissionError):module.members('dm',['student','bot'])


def test_conversation_pair_accepts_only_both_bound_identities(site,monkeypatch):
    module=importlib.import_module('raven_chat_bridge.personal_conversations')
    monkeypatch.setattr(module.ownership,'current_rows',lambda *a,**k:[{'user_id':'student'},{'user_id':'bot'}])
    module.members('dm',['student','bot'])


def test_foreign_or_revoked_personal_mapping_refused(site):
    module=importlib.import_module('raven_chat_bridge.personal_visibility')
    for row in ({'native_owner':'foreign','state':'active'},{'native_owner':'student','state':'revoked'}):
        with pytest.raises(site.f.PermissionError):module.allow([row],'student')
    module.allow([],'student')


def test_generic_personal_doctypes_have_no_role_permissions_and_unique_owner():
    folder=Path(__file__).resolve().parents[1]/'raven_chat_bridge/raven_chat_bridge/doctype'
    ownership=json.loads((folder/'assistant_personal_ownership/assistant_personal_ownership.json').read_text())
    fields={x['fieldname']:x for x in ownership['fields']}
    assert ownership['permissions']==[]
    assert fields['native_owner']['fieldtype']=='Link' and fields['native_owner']['options']=='User'
    assert fields['native_owner']['unique']==1
    assert fields['bot_id']['fieldtype']=='Data' and fields['bot_id']['unique']==1
    for field in ownership['fields']:
        assert field['read_only']==field['hidden']==field['no_copy']==1
    conversation=json.loads((folder/'assistant_personal_conversation/assistant_personal_conversation.json').read_text())
    assert conversation['permissions']==[]
    assert {'conversation_id','conversation_version','parent_channel_id','root_message_id','channel_id'}<=set(conversation['field_order'])
