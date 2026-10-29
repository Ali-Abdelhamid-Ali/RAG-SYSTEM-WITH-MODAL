"""Portable contract tests; native adapters are explicit doubles, not a bench."""
import importlib
import sys
import types
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest


@pytest.fixture
def bridge(monkeypatch):
    for name in tuple(sys.modules):
        if name == 'raven_chat_bridge' or name.startswith('raven_chat_bridge.'):
            monkeypatch.delitem(sys.modules, name)
    f = types.ModuleType('frappe')
    f.conf = {'raven_chat_bridge_enabled': 1, 'raven_service_auth_mode': 'signed',
              'raven_chat_bridge_student_roles': ['LMS Student'],
              'raven_chat_bridge_require_student_record': 0,
              'raven_chat_bridge_lms_sync_principal': 'sync-principal'}
    f.PermissionError = PermissionError
    f.get_installed_apps = lambda: []
    f.ValidationError = ValueError
    f.whitelist = lambda **kw: lambda fn: fn
    user = ContextVar('test_user', default='Guest')
    class Session:
        @property
        def user(self): return user.get()
        @user.setter
        def user(self, value): user.set(value)
    f.session = Session()
    f.local = types.SimpleNamespace(site='test.invalid')
    state = {'enrolled': True, 'published': 1, 'chapter_refs': [('C', 1)],
             'lesson_refs': [('new-chapter', 2)], 'locked': {'student-a': {'L2'}, 'student-b': set()}}
    def get_all(dt, **kw):
        if dt == 'Has Role': return []
        if dt == 'LMS Course': return [{'name': 'C', 'published': state['published'], 'upcoming': 0}]
        if dt == 'Course Lesson': return [{'name': n, 'course': 'C', 'chapter': 'stale-chapter', 'is_scorm_package': 0} for n in kw['filters']['name'][1] if n in {'L1', 'L2'}]
        if dt == 'Lesson Reference':
            return [{'lesson': n, 'parent': parent, 'idx': idx} for n in kw['filters']['lesson'][1] for parent, idx in state['lesson_refs']]
        if dt == 'Course Chapter': return [{'name': n, 'course': 'C', 'is_scorm_package': 0} for n in kw['filters']['name'][1]]
        if dt == 'Chapter Reference': return [{'chapter': n, 'parent': parent, 'idx': idx} for n in kw['filters']['chapter'][1] for parent, idx in state['chapter_refs']]
        raise AssertionError(dt)
    f.get_all = get_all
    f.db = types.SimpleNamespace(
        get_all=lambda *a, **k: ['LMS Student'],
        get_value=lambda dt, name, field: 1 if field == 'enabled' else 'Website User',
        exists=lambda dt, filters: False)
    f.get_meta = lambda dt: types.SimpleNamespace(has_field=lambda name: False)
    def has_column(dt, name):
        # Existing field counterexamples below replace get_value with metadata rows.
        try:
            return isinstance(f.db.get_value('Custom Field', {'dt': dt, 'fieldname': name}, [], as_dict=True), dict)
        except TypeError:
            return False
    f.db.has_column = has_column
    f.db.get_column_index = lambda *a, **kw: {'Key_name': 'synthetic_unique_index'}
    monkeypatch.setitem(sys.modules, 'frappe', f)
    for name in ['lms', 'lms.lms', 'lms.lms.utils', 'lms.lms.permissions']:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    utils = sys.modules['lms.lms.utils']
    utils.get_membership = lambda course: {'member': f.session.user} if state['enrolled'] else None
    permissions = sys.modules['lms.lms.permissions']
    permissions.get_lesson_gate = lambda course: (state['locked'].get(f.session.user, set()), None)
    module = importlib.import_module('raven_chat_bridge.lms_access')
    return module, f, state, permissions


def test_native_gate_is_owner_specific_fresh_and_context_restored(bridge):
    m, f, state, _ = bridge
    assert m.allowed_lms_lessons('student-a', 'C', ['L2', 'L1']) == ['L1']
    assert m.allowed_lms_lessons('student-b', 'C', ['L2']) == ['L2']
    state['locked']['student-b'] = {'L2'}
    assert m.allowed_lms_lessons('student-b', 'C', ['L2']) == []
    state['enrolled'] = False
    assert m.allowed_lms_lessons('student-a', 'C', ['L1']) == []
    assert f.session.user == 'Guest'


def test_native_exception_denies_and_restores_context(bridge):
    m, f, _, permissions = bridge
    def fail(course): raise RuntimeError('native unavailable')
    permissions.get_lesson_gate = fail
    with pytest.raises(PermissionError): m.allowed_lms_lessons('student-a', 'C', ['L1'])
    assert f.session.user == 'Guest'


def test_parallel_request_local_users_do_not_mix(bridge):
    m, f, _, permissions = bridge
    barrier = Barrier(2)
    def gate(course):
        barrier.wait(timeout=5)
        return ({'L2'} if f.session.user == 'student-a' else set(), None)
    permissions.get_lesson_gate = gate
    def run(owner):
        result = m.allowed_lms_lessons(owner, 'C', ['L2'])
        return result, f.session.user
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(run, ['student-a', 'student-b']))
    assert a == ([], 'Guest') and b == (['L2'], 'Guest')


@pytest.mark.parametrize('refs', [[('C', 1), ('C', 2)], [('C', 1), ('foreign', 1)], [('foreign', 1)], []])
def test_ambiguous_or_foreign_chapter_denies_all_read_placement(bridge, refs):
    m, _, state, _ = bridge
    state['chapter_refs'] = refs
    assert m.allowed_lms_lessons('student-a', 'C', ['L1']) == []


@pytest.mark.parametrize('refs', [[('new-chapter', 1), ('new-chapter', 2)], []])
def test_duplicate_or_deleted_lesson_reference_denies(bridge, refs):
    m, _, state, _ = bridge
    state['lesson_refs'] = refs
    assert m.allowed_lms_lessons('student-a', 'C', ['L1']) == []


@pytest.mark.parametrize('lessons', [[], ['L1', 'L1'], ['L1'] * 101, [' bad'], ['x\x00']])
def test_bad_batches_deny(bridge, lessons):
    m, _, _, _ = bridge
    with pytest.raises(PermissionError): m.allowed_lms_lessons('student-a', 'C', lessons)


def test_policy_handles_persisted_booleans_without_legacy_grant(bridge):
    m, f, _, _ = bridge
    for value in [False, 0]:
        f.conf['raven_chat_bridge_lms_access_required'] = value
        with pytest.raises(PermissionError): m.access_required()
    for value in ['false', 'true', 2]:
        f.conf['raven_chat_bridge_lms_access_required'] = value
        with pytest.raises(ValueError): m.access_required()
    f.conf['raven_chat_bridge_lms_access_required'] = 1
    with pytest.raises(PermissionError): m.require_access_contract(None)


def test_explicit_student_record_policy_and_service_identity(bridge):
    m, f, _, _ = bridge
    f.conf['raven_chat_bridge_require_student_record'] = 1
    with pytest.raises(PermissionError): m.allowed_lms_lessons('student-a', 'C', ['L1'])
    with pytest.raises(PermissionError): m.allowed_lms_lessons('sync-principal', 'C', ['L1'])


def test_endpoint_requires_explicit_contract_and_exact_response(bridge, monkeypatch):
    m, _, _, _ = bridge
    events = importlib.import_module('raven_chat_bridge.events')
    calls = []
    monkeypatch.setattr(events, '_require_callback_request', lambda **kw: calls.append(kw))
    with pytest.raises(PermissionError): m.authorize_lms_lessons(owner_user_id='student-a', course='C', lessons=['L1'])
    answer = m.authorize_lms_lessons(owner_user_id='student-a', course='C', lessons=['L2', 'L1'], contract_version='lms-access-v1')
    assert set(answer) == {'contract_version', 'owner_user_id', 'course', 'allowed_lessons', 'checked_at'}
    assert answer['allowed_lessons'] == ['L1'] and answer['checked_at'].endswith('Z')
    assert calls[-1]['channel_id'] is None and calls[-1]['require_channel_claim'] is False


def test_private_chat_file_is_not_republished_by_lesson_link(bridge, monkeypatch):
    m, _, _, _ = bridge
    read = importlib.import_module('raven_chat_bridge.lms_read')
    chat = {'name': 'chat-file', 'file_name': 'a.pdf', 'file_url': '/private/files/a.pdf', 'attached_to_doctype': 'Raven Message', 'is_private': 1}
    assert read._is_instructor_file(chat) is True
    monkeypatch.setattr(read, '_file_path', lambda name: pytest.fail('chat bytes opened'))
    assert read._attachment(chat) is None
    academic = dict(chat, name='academic-copy', attached_to_doctype='Course Lesson', attached_to_name='L1', attached_to_field='content')
    assert read._is_instructor_file(academic) is False
    # Same URL does not make the Raven-origin File ID academic.
    assert read._is_private_raven_file(chat) and not read._is_private_raven_file(academic)


def test_optional_wsgi_registry_covers_new_contract_routes():
    # Static registry check only: this portable image has no Werkzeug/Frappe.
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'raven_chat_bridge/wsgi_s2s_guard.py').read_text())
    assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == 'S2S_METHODS' for target in node.targets))
    methods = ast.literal_eval(assignment.value.args[0])
    assert {'raven_chat_bridge.lms_access.authorize_lms_lessons',
            'raven_chat_bridge.native_reader.library_identity'} <= methods


def test_compatibility_denies_disabled_policy_before_native_imports(bridge):
    _, f, _, _ = bridge
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    f.conf['raven_chat_bridge_lms_access_required'] = 0
    with pytest.raises(ValueError, match='requires lesson authorization'):
        compat.assert_native_compatibility()


def test_recovery_guard_runs_before_schema_mutation(bridge, monkeypatch):
    _, _, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    def fail(**kw): raise ValueError('native schema mismatch')
    monkeypatch.setattr(compat, 'assert_native_compatibility', fail)
    monkeypatch.setattr(p, 'ensure_student_bot_custom_field', lambda: pytest.fail('mutation before guard'))
    with pytest.raises(ValueError, match='native schema mismatch'): p.provision_lifecycle_schema()


def test_late_owned_field_conflict_preflight_is_read_only(bridge):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    target = p._FEEDBACK_FIELDS[-1]['fieldname']
    f.db.get_value = lambda dt, filters, fields, **kw: {'fieldtype': 'Unexpected'} if filters['fieldname'] == target else None
    f.get_doc = lambda *a, **kw: pytest.fail('preflight wrote a field')
    with pytest.raises(ValueError, match='conflicts'): p._preflight_owned_fields(selection=True)


def test_compatibility_schema_and_closed_install_policy(bridge, monkeypatch):
    _, f, _, permissions = bridge
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    def gate(course): return set(), None
    def membership(course, member=None): return None
    def send(channel_id, content=None, files=None, client_id=None, is_reply=False,
             linked_message=None, send_silently=False, link_doctype=None, link_document=None): pass
    permissions.get_lesson_gate = gate
    sys.modules['lms.lms.utils'].get_membership = membership
    for name in ['raven', 'raven.api', 'raven.api.raven_message']:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules['raven.api.raven_message'].send_message_with_attachments = send
    monkeypatch.setattr(compat, 'version', lambda dist: {'frappe': '16.34', 'lms': '2.63', 'raven': '3.0'}[dist])
    missing = set()
    def meta(dt):
        def field(name):
            kind, options = compat._REQUIRED_LINKS[(dt, name)]
            return types.SimpleNamespace(fieldtype=kind, options=options)
        return types.SimpleNamespace(has_field=lambda name: (dt, name) not in missing, get_field=field)
    f.get_meta = meta
    f.conf['raven_chat_bridge_enabled'] = 0
    compat.assert_native_compatibility(installing=True)
    f.conf['raven_chat_bridge_patch_features'] = True
    with pytest.raises(ValueError,match='selection tokens'):compat.assert_native_compatibility()
    def extended(channel_id, content=None, files=None, client_id=None, is_reply=False,
                 linked_message=None, send_silently=False, link_doctype=None, link_document=None,
                 library_selection_token=None): pass
    sys.modules['raven.api.raven_message'].send_message_with_attachments = extended
    compat.assert_native_compatibility()
    f.conf['raven_chat_bridge_patch_features'] = False
    compat.assert_native_compatibility(installing=True)
    missing.add(('LMS Course Progress', 'lesson'))
    with pytest.raises(ValueError, match='schema'): compat.assert_native_compatibility()
    missing.clear()
    f.conf['raven_chat_bridge_browser_auth_enabled'] = 1
    with pytest.raises(ValueError, match='disabled'): compat.assert_native_compatibility(installing=True)


def test_writable_student_user_field_is_rejected_before_write(bridge):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    f.db.get_value = lambda dt, filters, fields, **kw: (
        {'fieldtype': 'Link', 'options': 'User', 'unique': 1, 'read_only': 0}
        if filters['dt'] == 'Raven Bot' else None)
    f.get_doc = lambda *a, **kw: pytest.fail('preflight wrote schema')
    with pytest.raises(ValueError, match='conflicts'): p._preflight_owned_fields(selection=False)


def test_request_time_student_mapping_rejects_writable_schema(bridge):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    f.db.get_value = lambda *a, **kw: {'fieldtype': 'Link', 'options': 'User', 'unique': 1, 'read_only': 0}
    with pytest.raises(ValueError, match='read-only'): p._require_student_bot_custom_field()


def test_malformed_activation_never_breaks_native_message_hook(bridge):
    _, f, _, _ = bridge
    events = importlib.import_module('raven_chat_bridge.events')
    f.conf['raven_chat_bridge_enabled'] = 'true'
    f.get_all = lambda *a, **kw: pytest.fail('disabled hook read data')
    events.enqueue_student_message(types.SimpleNamespace())
    events.enqueue_edited_student_message(types.SimpleNamespace())
    assert events._feature_enabled() is False


@pytest.mark.parametrize('property_name', ['hidden', 'read_only', 'no_copy', 'options', 'default'])
def test_every_feedback_security_property_conflict_stops_before_ddl(bridge, monkeypatch, property_name):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    monkeypatch.setattr(compat, 'assert_native_compatibility', lambda **kw: None)
    # Isolate metadata preflight here; native compatibility has separate tests.
    spec = dict(p._feedback_field_specs()[-1])
    spec[property_name] = 0 if property_name in {'hidden', 'read_only', 'no_copy'} else 'unexpected'
    f.db.get_value = lambda dt, filters, fields, **kw: spec if filters['fieldname'] == spec['fieldname'] else None
    for name in ['ensure_student_bot_custom_field', 'ensure_message_handoff_custom_fields', 'ensure_native_feedback_custom_fields']:
        monkeypatch.setattr(p, name, lambda: pytest.fail('DDL before feedback conflict detected'))
    with pytest.raises(ValueError, match='conflicts'): p.provision_lifecycle_schema()


def test_handoff_implicit_empty_options_conflict_is_preflighted(bridge, monkeypatch):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    spec = dict(next(s for s in p._handoff_field_specs() if s['fieldtype'] == 'Data'))
    spec['options'] = 'unexpected'
    f.db.get_value = lambda dt, filters, fields, **kw: spec if filters['fieldname'] == spec['fieldname'] else None
    f.get_doc = lambda *a, **kw: pytest.fail('preflight wrote schema')
    with pytest.raises(ValueError, match='conflicts'): p._preflight_owned_fields(selection=False)


@pytest.mark.parametrize('collision', ['standard_field', 'stray_column', 'missing_owned_column', 'missing_unique_index'])
def test_native_schema_collision_and_index_gaps_stop_before_any_write(bridge, monkeypatch, collision):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    compat = importlib.import_module('raven_chat_bridge.lms_compatibility')
    monkeypatch.setattr(compat, 'assert_native_compatibility', lambda **kw: None)
    target = p.STUDENT_USER_FIELD
    existing = {'fieldtype': 'Link', 'options': 'User', 'unique': 1, 'read_only': 1}
    f.db.get_value = lambda dt, filters, fields, **kw: existing if filters['fieldname'] == target and collision.startswith('missing_') else None
    f.get_meta = lambda dt: types.SimpleNamespace(has_field=lambda name: name == target and collision == 'standard_field')
    f.db.has_column = lambda dt, name: name == target and collision in {'stray_column', 'missing_unique_index'}
    f.db.get_column_index = lambda *a, **kw: None
    for name in ['ensure_student_bot_custom_field', 'ensure_message_handoff_custom_fields', 'ensure_native_feedback_custom_fields']:
        monkeypatch.setattr(p, name, lambda: pytest.fail('schema mutation before collision/index guard'))
    with pytest.raises(ValueError): p.provision_lifecycle_schema()


def test_existing_owned_mapping_requires_actual_single_column_unique_index(bridge):
    _, f, _, _ = bridge
    p = importlib.import_module('raven_chat_bridge.provisioning')
    f.db.get_value = lambda dt, filters, fields, **kw: (
        {'fieldtype': 'Link', 'options': 'User', 'unique': 1, 'read_only': 1}
        if filters['fieldname'] == p.STUDENT_USER_FIELD else None)
    calls = []
    f.db.get_column_index = lambda *a, **kw: calls.append((a, kw)) or {'Key_name': 'native_unique'}
    p._preflight_owned_fields(selection=False)
    assert calls == [(('tabRaven Bot', p.STUDENT_USER_FIELD), {'unique': True})]
