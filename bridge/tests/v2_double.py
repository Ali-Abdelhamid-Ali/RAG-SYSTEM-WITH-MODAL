# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Transactional native double. No HTTP, Redis, bench or inference is simulated as live."""
import base64
import copy
import importlib
import json
import re
import secrets
import sys
import types
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import pytest

A, B = 'student-a@example.invalid', 'student-b@example.invalid'


def matches(row, filters):
    for key, expected in (filters or {}).items():
        actual = row.get(key)
        if isinstance(expected, list):
            op, value = expected
            if op == 'in' and actual not in value:
                return False
            if op == '<=' and (actual is None or actual > value):
                return False
        elif actual != expected:
            return False
    return True


@pytest.fixture
def site(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    # Exercise the SDK actually shipped to Press, without installing into the
    # shared venv (which can contain an older standalone distribution).
    wheel = next((Path(__file__).resolve().parents[1] / 'vendor').glob('raven_service_auth-0.2.1-*.whl'))
    monkeypatch.syspath_prepend(str(wheel))
    for name in tuple(sys.modules):
        if name in ('raven_chat_bridge', 'raven_service_auth') or name.startswith(('raven_chat_bridge.', 'raven_service_auth.')):
            monkeypatch.delitem(sys.modules, name)
    f = types.ModuleType('frappe')
    f.conf = {'raven_chat_bridge_enabled': True, 'raven_service_auth_mode': 'signed', 'raven_service_auth_environment': 'production', 'assistant_profile': 'a0', 'assistant_generation_enabled': True, 'assistant_view_enabled': True,
        'assistant_library_push_enabled': False, 'assistant_policy_lock_coverage': True, 'assistant_authorization_mode': 'policy_locks', 'assistant_service_bot': 'university-bot',
        'assistant_pilot_principals': [A, B], 'assistant_pilot_courses': ['C'], 'assistant_course_semesters': {'C': 'semester-1'},
        'raven_chat_bridge_student_roles': ['LMS Student'], 'raven_chat_bridge_require_student_record': False,
        'raven_service_auth_api_authority': 'rag.invalid', 'raven_chat_service_url': 'https://rag.invalid',
        'raven_chat_bridge_lms_access_required': True}
    f.session = types.SimpleNamespace(user=A)
    f.local = types.SimpleNamespace(site='university.invalid', response={})
    f.PermissionError, f.ValidationError = PermissionError, ValueError
    f.DuplicateEntryError = type('DuplicateEntryError', (Exception,), {})
    f.whitelist = lambda **kw: lambda fn: fn
    f.get_installed_apps = lambda: ['frappe', 'lms', 'raven_chat_bridge']
    f.utils = types.SimpleNamespace(strip_html_tags=lambda value: re.sub('<[^>]*>', '', value))
    f.parse_json = json.loads
    f.get_roles = lambda user: ['System Manager'] if user == 'operator' else []
    stamp = datetime(2026, 10, 18, 12, 0, 0, 123000)
    rows, trace, realtime, snapshots = {}, [], [], {}
    class Doc(types.SimpleNamespace):
        def insert(self, **kw):
            if self.name in rows.setdefault(self.doctype, {}):
                raise f.DuplicateEntryError()
            rows[self.doctype][self.name] = {k: v for k, v in vars(self).items() if k != '_before'}
            trace.append(('insert', self.doctype, self.name))
            if self.doctype == 'Assistant Outbox':
                importlib.import_module('raven_chat_bridge.events').control_created(self)
            return self
        def get(self, key):
            return getattr(self, key, None)
        def get_doc_before_save(self):
            return getattr(self, '_before', None)
    class Callbacks:
        def __init__(self):
            self.callbacks = []
        def add(self, callback):
            self.callbacks.append(callback)
        def run(self):
            callbacks, self.callbacks = self.callbacks, []
            for callback in callbacks:
                callback()
        def reset(self):
            self.callbacks.clear()
    class DB:
        durable = {}
        after_commit = Callbacks()
        def get_value(self, doctype, filters, fields='name', as_dict=False, **kw):
            trace.append(('get_value', doctype, filters, kw))
            candidates = self.get_all(doctype, filters=filters if isinstance(filters, dict) else {'name': filters})
            if not candidates:
                return None
            row = candidates[0]
            if isinstance(fields, str):
                return row.get(fields)
            return {k: row.get(k) for k in fields} if as_dict else tuple(row.get(k) for k in fields)
        def exists(self, doctype, filters):
            return self.get_value(doctype, filters, 'name')
        def get_values(self, doctype, filters, fieldname, *, as_dict, limit, for_update, cache):
            trace.append(('get_values', doctype, {'for_update': for_update, 'cache': cache}))
            assert as_dict
            return self.get_all(doctype, filters=filters, fields=fieldname, limit=limit)
        def get_all(self, doctype, filters=None, fields=None, pluck=None, limit_page_length=None, limit=None, **kw):
            trace.append(('read', doctype))
            result = [dict(row) for row in rows.get(doctype, {}).values() if matches(row, filters)]
            count = limit_page_length or limit
            if count:
                result = result[kw.get('limit_start', 0):kw.get('limit_start', 0) + count]
            if pluck:
                return [row.get(pluck) for row in result]
            return [{key: row.get(key) for key in fields} for row in result] if fields else result
        def set_value(self, doctype, name, values, value=None, **kw):
            if isinstance(values, str):
                values = {values: value}
            rows[doctype][name].update(values)
        def sql(self, sql, params=(), as_dict=False):
            trace.append(('sql', sql))
            if sql.startswith('SET SESSION'):
                return []
            if 'message_batch_id=%s' in sql:
                return self.get_all('Raven Message', filters={'message_batch_id': params[0]}, fields=['name', 'owner', 'channel_id'])
            dt = sql.split('`tab', 1)[1].split('`', 1)[0]
            return [copy.deepcopy(rows[dt][params[0]])] if params[0] in rows.get(dt, {}) else []
        def commit(self):
            trace.append(('commit',))
            self.durable = copy.deepcopy(rows)
            if hasattr(self.after_commit, 'run'):
                self.after_commit.run()
        def rollback(self, save_point=None):
            replacement = snapshots[save_point] if save_point else self.durable
            rows.clear(); rows.update(copy.deepcopy(replacement))
            if not save_point and hasattr(self.after_commit, 'reset'):
                self.after_commit.reset()
            trace.append(('rollback',))
        def savepoint(self, name):
            snapshots[name] = copy.deepcopy(rows)
        def close(self):
            trace.append(('close',))
        def add_unique(self, *a):
            trace.append(('unique', a))
        def add_index(self, *a):
            trace.append(('index', a))
    f.db = DB()
    f.get_all = f.db.get_all
    def get_doc(doctype, name=None):
        if isinstance(doctype, dict):
            return Doc(**doctype)
        trace.append(('doc', doctype, name))
        return Doc(**rows[doctype][name])
    f.get_doc = get_doc
    f.get_meta = lambda dt: types.SimpleNamespace(has_field=lambda field: False)
    f.publish_realtime = lambda name, value, **kw: realtime.append((name, value, kw))
    f.enqueue = lambda *a, **kw: trace.append(('enqueue', a, kw))
    f.cache = types.SimpleNamespace(lock=lambda *a, **kw: nullcontext())
    f.logger = lambda *a, **kw: types.SimpleNamespace(info=lambda value: trace.append(('observation', json.loads(value))))
    monkeypatch.setitem(sys.modules, 'frappe', f)
    # Explicit framework dependency double: this venv has no Frappe/Werkzeug.
    wrappers = types.ModuleType('werkzeug.wrappers')
    class Response:
        def __init__(self, data, content_type=None, headers=None):
            self.data, self.content_type, self.headers = data, content_type, headers or {}
        def get_json(self):
            return json.loads(self.data)
    wrappers.Response = Response
    monkeypatch.setitem(sys.modules, 'werkzeug', types.ModuleType('werkzeug'))
    monkeypatch.setitem(sys.modules, 'werkzeug.wrappers', wrappers)
    for name in ('lms', 'lms.lms', 'lms.lms.permissions', 'lms.lms.utils'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    state = {'enrolled': True, 'locked': set()}
    sys.modules['lms.lms.utils'].get_membership = lambda course: state['enrolled']
    sys.modules['lms.lms.permissions'].get_lesson_gate = lambda course: (state['locked'], None)
    def put(dt, name, **fields):
        rows.setdefault(dt, {})[name] = dict(doctype=dt, name=name, **fields)
    put('Raven Bot', 'university-bot', raven_user='service-user', is_ai_bot=0)
    for user, suffix in ((A, 'a'), (B, 'b')):
        put('User', user, enabled=1, user_type='Website User')
        put('Has Role', 'role-' + suffix, parent=user, parenttype='User', role='LMS Student')
        put('Raven User', 'user-' + suffix, user=user, type='User', enabled=1)
        put('Raven Channel', 'dm-' + suffix, is_direct_message=1, is_thread=0, type='Private', dm_user_1='user-' + suffix,
            dm_user_2='service-user', assistant_course='C')
        put('Raven Channel Member', 'member-' + suffix, channel_id='dm-' + suffix, user_id='user-' + suffix)
        put('Raven Message', 'q-' + suffix, owner=user, channel_id='dm-' + suffix, text='<p>question ' + suffix + '</p>',
            is_bot_message=0, message_type='Text', modified=stamp, message_batch_id='batch-' + suffix)
    put('LMS Course', 'C', published=1, upcoming=0)
    put('LMS Enrollment', 'enrollment-a', course='C', member=A)
    put('LMS Enrollment', 'enrollment-b', course='C', member=B)
    put('Course Lesson', 'L1', course='C', chapter='CH', is_scorm_package=0)
    put('Course Chapter', 'CH', course='C', is_scorm_package=0)
    put('Lesson Reference', 'LR', lesson='L1', parent='CH', parenttype='Course Chapter', parentfield='lessons', idx=1)
    put('Chapter Reference', 'CR', chapter='CH', parent='C', parenttype='LMS Course', parentfield='chapters', idx=1)
    put('File', 'PDF', modified=stamp, file_url='/private/files/lecture.pdf', file_name='lecture.pdf',
        attached_to_doctype='Course Lesson', attached_to_name='L1', attached_to_field='content')
    identity = tmp_path / 'identity.json'; identity.write_text(json.dumps({'key_b64': base64.b64encode(secrets.token_bytes(32)).decode()})); identity.chmod(0o600)
    f.conf['assistant_identity_keyring_file'] = str(identity)
    card_key = tmp_path / 'card-metadata.json'
    card_key.write_text(json.dumps({'active_key_id': 'card-test', 'keys': {'card-test': base64.b64encode(secrets.token_bytes(32)).decode()}}))
    card_key.chmod(0o600)
    f.conf['assistant_card_metadata_keyring_file'] = str(card_key)
    f.conf['assistant_manifest_pins'] = {
        'pins': dict(model_id='medmo-8b-fp8', template_version='1', policy_version='1',
            **{name: 'a' * 64 for name in ('model_digest', 'tokenizer_digest', 'image_digest', 'template_digest',
                'policy_digest', 'embedding_digest', 'reranker_digest')}),
        'deployment': dict(workspace_id='university', app_id='medmo', deployment_id='medmo-prod',
            compute_region='approved', routing_region='approved', data_class='approved', approval_version='1')}

    storage = importlib.import_module('raven_chat_bridge.storage')
    policy = importlib.import_module('raven_chat_bridge.policy')
    policy.provision_site_lock()
    f.db.commit()
    trace.clear()
    return types.SimpleNamespace(f=f, rows=rows, trace=trace, realtime=realtime, put=put, state=state,
        storage=storage, policy=policy, events=importlib.import_module('raven_chat_bridge.events'), Doc=Doc)
