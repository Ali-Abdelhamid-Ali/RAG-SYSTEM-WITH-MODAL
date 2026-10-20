# ruff: noqa: F811 - pytest fixtures are imported and injected by name
"""Audited eye_college policy at student, indexing, delivery and viewer gates."""
import hashlib
import importlib
import json
import re
import sys
import types
from pathlib import Path

import pytest

from bridge.tests.test_v2_files import catalog
from bridge.tests.test_v2_runtime import sealed
from bridge.tests.v2_double import A
from bridge.tests.v2_double import site as site  # noqa: F401


@pytest.fixture
def native(site, monkeypatch):
    """Execute the vendor's source-pinned excerpt against the local ORM double."""
    class Row(dict):
        __getattr__ = dict.__getitem__

    original_value = site.f.db.get_value
    original_all = site.f.get_all

    def get_value(*args, **kwargs):
        value = original_value(*args, **kwargs)
        return Row(value) if isinstance(value, dict) else value

    def get_all(*args, **kwargs):
        start = kwargs.pop('limit_start', 0)
        return [Row(row) for row in original_all(*args, **kwargs)][start:]

    monkeypatch.setattr(site.f.db, 'get_value', get_value)
    monkeypatch.setattr(site.f, 'get_all', get_all)
    monkeypatch.setattr(site.f, 'get_installed_apps', lambda: ['frappe', 'lms', 'eye_college'])
    module = types.ModuleType('eye_college.demo.isolation')
    module.frappe, module.re = site.f, re
    module.DEMO_RE = r'^\s*(#{1,6}\s*)?\[EC-DEMO\]'
    fixture = Path(__file__).parent / 'fixtures/eye_college_demo_policy.py.fixture'
    manifest = json.loads(fixture.with_name('eye_college_demo_policy.manifest.json').read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == manifest['excerpt_sha256']
    exec(compile(fixture.read_text(), str(fixture), 'exec'), module.__dict__)
    for name in ('eye_college', 'eye_college.demo'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def mark_demo(site, marker):
    if marker == 'linked_education':
        site.put('Course', 'ordinary-education', course_name='## [EC-DEMO] protected', lms_course='C')
    else:
        doctype, name = {'course': ('LMS Course', 'C'), 'chapter': ('Course Chapter', 'CH'), 'lesson': ('Course Lesson', 'L1')}[marker]
        site.rows[doctype][name]['title'] = '# [EC-DEMO] protected'


@pytest.mark.parametrize('mode', ['fresh_reads', 'policy_locks'])
@pytest.mark.parametrize('marker', ['course', 'linked_education', 'chapter', 'lesson'])
def test_demo_revoke_blocks_allowlist_upload_delivery_and_every_view(site, native, monkeypatch, tmp_path, marker, mode):  # noqa: ARG001
    site.f.conf['assistant_authorization_mode'] = mode
    vault, _, _, _, result, job = sealed(site, tmp_path)
    files, event, row = catalog(site, monkeypatch, tmp_path)
    vault.store_result(result, job)
    site.f.db.commit()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    assert vault.view_answer(vault_id).get_json()['message']['answer'].startswith('ANSWER CANARY')
    mark_demo(site, marker)
    site.f.db.commit()
    access = importlib.import_module('raven_chat_bridge.lms_access')
    assert access.allowed_lms_lessons(A, 'C', ['L1']) == []
    assert site.f.session.user == A
    assert site.policy.resources(None, 'C') == []
    monkeypatch.setattr(files.transport, 'put_part', lambda *_: pytest.fail('demo bytes sent'))
    with pytest.raises(PermissionError):
        files._upload(row, event, None, None, files.time.monotonic() + 5)
    monkeypatch.setattr(vault, 'AESGCM', lambda *_: pytest.fail('demo answer decrypted'))
    with pytest.raises(PermissionError, match='answer is not available'):
        vault.view_answer(vault_id)
    # A previously indexed source is withdrawn by a positive deny decision.
    site.f.conf['assistant_tombstone_journal_file'] = str(tmp_path / 'tombstones.jsonl')
    files.reconcile()
    assert next(iter(site.rows[site.storage.TOMBSTONE].values()))['scope_id'] == event.catalog.resource.resource_id


@pytest.mark.parametrize('broken', ['missing_module', 'missing_function', 'missing_apps', 'malformed_apps', 'malformed_result', 'native_failure'])
def test_installed_policy_failure_denies_student_indexing_and_view(site, native, monkeypatch, tmp_path, broken):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    files, _, _ = catalog(site, monkeypatch, tmp_path)
    vault.store_result(result, job)
    site.f.db.commit()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    if broken == 'missing_module':
        monkeypatch.setitem(sys.modules, 'eye_college.demo.isolation', None)
    elif broken == 'missing_function':
        monkeypatch.delattr(native, 'record_is_demo')
    elif broken == 'missing_apps':
        monkeypatch.delattr(site.f, 'get_installed_apps')
    elif broken == 'malformed_apps':
        monkeypatch.setattr(site.f, 'get_installed_apps', lambda: 'eye_college')
    elif broken == 'malformed_result':
        monkeypatch.setattr(native, 'record_is_demo', lambda *_: None)
    else:
        def fail(*_):
            raise RuntimeError('native unavailable')
        monkeypatch.setattr(native, 'record_is_demo', fail)
    with pytest.raises(PermissionError):
        site.policy.resources(A, 'C')
    # Failure is not a positive withdrawal: never tombstone on missing policy.
    with pytest.raises(PermissionError):
        files.reconcile()
    assert not site.rows.get(site.storage.TOMBSTONE)
    with pytest.raises(PermissionError, match='answer is not available'):
        vault.view_answer(vault_id)


def test_uninstalled_policy_is_noop_but_cannot_grant_native_access(site):
    visible = importlib.import_module('raven_chat_bridge.lms_policy').visible
    assert visible('LMS Course', 'C') is True
    assert site.policy.resources(A, 'C')
    site.state['locked'] = {'L1'}
    with pytest.raises(PermissionError):
        site.policy.resources(A, 'C')


def test_demo_policy_also_refuses_delivery_after_generation(site, native, tmp_path):  # noqa: ARG001
    vault, _, _, _, result, job = sealed(site, tmp_path)
    mark_demo(site, 'linked_education')
    vault.store_result(result, job)
    assert not site.rows.get(site.storage.VAULT)
    receipt = next(row for row in site.rows[site.storage.INBOX].values() if row['record_kind'] == 'receipt')
    assert receipt['outcome'] == 'refused'
