"""One bot, native student role and per-student private DM commissioning."""
import importlib
import types

import pytest
from bridge.tests.v2_double import A, B, site as site  # noqa: F401


def test_two_students_reuse_same_service_bot_with_separate_dms(site, monkeypatch):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    bot = p.service_bot()
    bot.create_direct_message_channel = lambda user: 'dm-a' if user == A else 'dm-b'
    monkeypatch.setattr(p, 'service_bot', lambda: bot)
    monkeypatch.setattr(p, '_current_student_raven_user', lambda user: 'user-a' if user == A else 'user-b')
    first = p.ensure_assistant()
    site.f.session.user = B
    second = p.ensure_assistant()
    assert first['bot_name'] == second['bot_name'] and first['parent_channel_id'] != second['parent_channel_id']
    assert len(site.rows['Raven Bot']) == 1


def test_provisioning_never_grants_student_erp_roles_or_uses_role_cache(site):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    assert p.has_configured_student_role(A)
    site.rows['Has Role']['role-a']['role'] = 'removed'
    assert not p.has_configured_student_role(A)
    with pytest.raises(PermissionError): p.ensure_assistant()


def test_native_ai_enabled_is_refused_even_when_generation_disabled(site):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    site.f.conf['assistant_generation_enabled'] = False
    site.rows['Raven Bot']['university-bot']['is_ai_bot'] = 1
    with pytest.raises(PermissionError): p.ensure_assistant()


def test_lifecycle_compatibility_guard_runs_before_any_schema_mutation(site, monkeypatch):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    def fail(**kw): raise ValueError('schema incompatible')
    monkeypatch.setattr(compat, 'assert_native_compatibility', fail)
    before = list(site.trace)
    with pytest.raises(ValueError): p.provision_lifecycle_schema()
    assert site.trace == before


def test_bridge_raven_role_grant_cannot_promote_website_student_to_desk(site):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    roles = [types.SimpleNamespace(role='LMS Student'), types.SimpleNamespace(role='Raven User')]
    site.put('Role', 'Raven User', desk_access=1)
    before = types.SimpleNamespace(user_type='Website User')
    doc = types.SimpleNamespace(name=A, user_type='System User', flags=types.SimpleNamespace(raven_chat_bridge_grant=True),
        is_new=lambda: False, get_doc_before_save=lambda: before, get=lambda name: roles if name == 'roles' else None)
    p.keep_bridge_student_website_user(doc)
    assert doc.user_type == 'Website User'
