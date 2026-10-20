# ruff: noqa: F811 -- pytest injects the imported native fixture by name
"""Real native runtime attestation consumed by the strict WP9 verifier, offline."""
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridge.tests.v2_double import site as site  # noqa: F401
from tools.raven_linkage.core import collect, verify_config
from tools.raven_linkage.fixtures import FixtureClient


@pytest.fixture
def probe(site, monkeypatch):
    fixture = json.loads((Path(__file__).resolve().parents[2] / 'test/tools/raven_linkage/fixtures/a0.json').read_text())
    row = fixture['documents']['Raven Bot'][0]
    site.rows['Raven Bot'] = {row['name']: {'doctype': 'Raven Bot', **row}}
    site.f.conf['assistant_service_bot'] = row['name']
    site.f.session.user = 'operator'
    hooks = importlib.import_module('raven_chat_bridge.hooks')
    resolved = {'on_session_creation':hooks.on_session_creation,'on_logout':hooks.on_logout,'auth_hooks':hooks.auth_hooks, 'doc_events': hooks.doc_events, 'after_request': hooks.after_request, 'override_whitelisted_methods': hooks.override_whitelisted_methods,
                'override_doctype_class': {}, 'extend_doctype_class': hooks.extend_doctype_class,
                'has_permission':hooks.has_permission}
    monkeypatch.setattr(site.f, 'get_hooks', lambda name, default=None: resolved.get(name, default), raising=False)
    monkeypatch.setitem(sys.modules, 'raven', SimpleNamespace(__version__='3.0.0'))
    for key in ('LANGCHAIN_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGSMITH_TRACING'):
        monkeypatch.delenv(key, raising=False)
    module = importlib.import_module('raven_chat_bridge.commissioning')
    return SimpleNamespace(module=module, api=FixtureClient(fixture), label=row['bot_name'],
                           name=row['name'], hooks=resolved)


def status(probe):
    return probe.module.linkage_status(bot_name=probe.label).get_json()['message']


def test_real_native_attestation_passes_strict_linkage_verifier_and_is_read_only(site, probe):
    response = probe.module.linkage_status(bot_name=probe.label)
    assert response.headers['Cache-Control'] == 'no-store'
    assert verify_config(collect(probe.api, probe.label), probe.label, response.get_json()['message']) == []
    assert not any(call[0] in ('insert', 'enqueue', 'commit', 'sql') for call in site.trace)


def test_read_only_probe_supports_the_verifier_get_transport(site, monkeypatch):
    methods = []
    monkeypatch.setattr(site.f, 'whitelist', lambda **kwargs: lambda fn: (methods.append((fn.__name__, kwargs['methods'])), fn)[1])
    importlib.import_module('raven_chat_bridge.commissioning')
    assert dict(methods) == {'linkage_status': ['GET', 'POST'], 'acceptance_chain': ['GET'], 'acceptance_revocation_state': ['GET']}


def test_student_probe_denied_before_native_inventory(site, probe):
    site.f.session.user = 'student-a@example.invalid'
    site.trace.clear()
    with pytest.raises(PermissionError):
        status(probe)
    assert site.trace == []


def test_probe_cannot_select_an_arbitrary_bot(probe):
    with pytest.raises(PermissionError):
        probe.module.linkage_status(bot_name='unrelated-bot')


@pytest.mark.parametrize('doctype,event', [('Raven Message', 'before_insert'), ('Raven Message', 'before_save'),
                                          ('Raven Bot', 'before_save'), ('Raven Channel', 'validate')])
def test_missing_effective_guard_fails_dispatch_attestation(probe, monkeypatch, doctype, event):
    monkeypatch.setitem(probe.hooks['doc_events'][doctype], event, [])
    assert 'runtime_native_dispatch_blocked' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


def test_duplicate_legacy_bot_is_in_complete_inventory(site, probe, monkeypatch):
    monkeypatch.setattr(site.f, 'get_meta', lambda _doctype: SimpleNamespace(has_field=lambda _field: True))
    site.put('Raven Bot', 'legacy-bot', bot_name='old-label', student_user='synthetic-user')
    assert status(probe)['service_bot_names'] == ['legacy-bot', probe.name]
    assert 'runtime_service_bot_inventory' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


def test_resolved_other_app_hooks_are_reported_and_refused(probe):
    probe.hooks['override_doctype_class']['Raven Message'] = ['other_app.CustomMessage']
    assert 'legacy_message_class_wrapper' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


def test_installed_raven_upgrade_is_reported_and_refused(probe, monkeypatch):
    monkeypatch.setitem(sys.modules, 'raven', SimpleNamespace(__version__='3.1.0'))
    assert 'runtime_raven_version' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


def test_ambient_tracing_is_reported_and_refused(probe, monkeypatch):
    monkeypatch.setenv('LANGSMITH_TRACING', 'true')
    assert 'runtime_tracing_enabled' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


@pytest.mark.parametrize('value', [[], ['raven_chat_bridge.ui_bootstrap.after_request'] * 2])
def test_loader_hook_required_exactly_once(probe, value):
    probe.hooks['after_request'] = value
    assert 'runtime_spa_loader_hook' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))


def test_new_loader_does_not_allow_other_bridge_after_request_hook(probe):
    probe.hooks['after_request'] = ['raven_chat_bridge.ui_bootstrap.after_request', 'raven_chat_bridge.other_hook']
    assert 'legacy_hook_after_request' in verify_config(collect(probe.api, probe.label), probe.label, status(probe))
