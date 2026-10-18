# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Two students, one service bot: native DM and batch boundaries remain private."""
import hashlib
import importlib
import json
import types
from pathlib import Path

import pytest

from bridge.tests.v2_double import A, B  # noqa: F401
from bridge.tests.v2_double import site as site


@pytest.mark.parametrize('channel', ['dm-b', 'missing'])
def test_foreign_or_unknown_channel_denies_before_source_content(site, channel):
    with pytest.raises((PermissionError, KeyError)):
        site.events.require_channel(A, channel)
    assert not any(item[:2] == ('doc', 'Raven Message') for item in site.trace)


def test_native_existing_batch_leak_is_closed_before_native_reads(site):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    fixture = Path(__file__).with_name('fixtures') / 'pinned_send_batch.py.fixture'
    manifest = json.loads(fixture.with_name('pinned_send_batch.manifest.json').read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == manifest['fixture_sha256']
    native = types.ModuleType('native')
    native.__dict__.update(frappe=site.f, _=lambda text: text)
    exec(compile(fixture.read_text(), str(fixture), 'exec'), native.__dict__)
    site.f.session.user = B
    assert native.send_message_with_attachments(channel_id='dm-b', content='retry', client_id='batch-a')[0].text == '<p>question a</p>'
    site.trace.clear()
    site.f.form_dict = {'cmd': 'raven.api.raven_message.send_message_with_attachments', 'channel_id': 'dm-b', 'client_id': 'batch-a'}
    with pytest.raises(PermissionError):
        guard.before_request()
    assert not any(item[:2] == ('doc', 'Raven Message') for item in site.trace)
    assert any(item[0] == 'sql' and 'LOCK IN SHARE MODE' in item[1] for item in site.trace)


def test_own_native_retry_passes_and_guard_survives_dispatch_kill_switch(site):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    site.f.form_dict = {'cmd': 'raven.api.raven_message.send_message_with_attachments', 'channel_id': 'dm-a', 'client_id': 'batch-a'}
    site.f.conf['assistant_generation_enabled'] = False
    guard.before_request()
    site.f.session.user = B
    with pytest.raises(PermissionError):
        guard.before_request()


@pytest.mark.parametrize('change', ['public', 'thread', 'third_member', 'foreign_member'])
def test_dm_cannot_become_public_thread_or_add_third_student(site, change):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    doc = site.f.get_doc('Raven Channel', 'dm-a')
    if change == 'public': doc.type = 'Public'
    elif change == 'thread': doc.is_thread = 1
    else:
        member = types.SimpleNamespace(channel_id='dm-a', user_id='user-b' if change == 'third_member' else 'outsider')
        with pytest.raises(PermissionError): guard.member_guard(member)
        return
    with pytest.raises(PermissionError): guard.validate_private_assistant_channel(doc)


def test_single_bot_has_no_per_student_owner_and_native_ai_must_be_disabled(site):
    p = importlib.import_module('raven_chat_bridge.provisioning')
    first = p.service_bot()
    site.f.session.user = B
    assert p.service_bot().name == first.name and len(site.rows['Raven Bot']) == 1
    site.rows['Raven Bot']['university-bot']['is_ai_bot'] = 1
    with pytest.raises(PermissionError): p.service_bot()


def test_removed_student_role_or_membership_denies_next_check(site):
    site.rows['Has Role']['role-a']['role'] = 'No longer student'
    with pytest.raises(PermissionError): site.events.require_channel(A, 'dm-a')
    site.rows['Has Role']['role-a']['role'] = 'LMS Student'
    del site.rows['Raven Channel Member']['member-a']
    with pytest.raises(PermissionError): site.events.require_channel(A, 'dm-a')


def test_student_cannot_set_owner_or_course_via_generic_channel_save(site):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    doc = site.f.get_doc('Raven Channel', 'dm-a')
    doc._before = site.f.get_doc('Raven Channel', 'dm-a')
    doc.assistant_course = 'foreign-course'
    with pytest.raises(PermissionError): guard.validate_private_assistant_channel(doc)


def test_native_double_dispatch_is_refused_before_controller_and_with_master_off(site):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    site.f.conf['raven_chat_bridge_enabled'] = False
    site.f.conf['assistant_generation_enabled'] = False
    site.rows['Raven Bot']['university-bot']['is_ai_bot'] = 1
    # before_insert/before_save run before native on_update can enqueue AI.
    with pytest.raises(PermissionError): guard.validate_message(site.f.get_doc('Raven Message', 'q-a'))
    with pytest.raises(PermissionError): guard.validate_bot(site.f.get_doc('Raven Bot', 'university-bot'))


def test_student_cannot_impersonate_service_bot_reference_card(site):
    guard = importlib.import_module('raven_chat_bridge.raven_message_guard')
    source = site.f.get_doc('Raven Message', 'q-a'); source.is_bot_message = 1
    with pytest.raises(PermissionError): guard.validate_message(source)
    source.is_bot_message = 0; source.owner = B
    with pytest.raises(PermissionError): guard.validate_message(source)
