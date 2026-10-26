"""Offline discovery contract: student session, scoped metadata, no mutations."""
import copy
import importlib
import types

import pytest

from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site  # noqa: F401 - shared fixture

FLAGS = ('assistant_generation_enabled', 'assistant_general_answer_enabled',
         'assistant_view_enabled', 'assistant_wake_enabled')


@pytest.fixture
def bootstrap(site, monkeypatch):
    decorators = []

    def whitelist(**options):
        decorators.append(options)
        return lambda function: function

    monkeypatch.setattr(site.f, 'whitelist', whitelist)
    module = importlib.import_module('raven_chat_bridge.api_bootstrap')
    return module.get_assistant_bootstrap, decorators


def test_exact_contract_and_no_config_leak_or_mutation(site, bootstrap):
    endpoint, decorators = bootstrap
    site.f.conf.update(assistant_general_answer_enabled=1, assistant_wake_enabled=0,
                       unrelated_private_setting='PRIVATE-CONFIG-CANARY')
    before = copy.deepcopy(site.rows)
    response = endpoint()
    assert decorators == [{'methods': ['POST']}]
    assert response.get_json() == {'message': {
        'service_bot': 'university-bot',
        'enabled': {'generation': True, 'general_answer': True, 'view': True, 'wake': False},
        'pilot': {'in_scope': True},
        'status_protocol': 'question-card-v1',
        'reference_card_fields': ['text', 'content'],
        'viewer_method': 'raven_chat_bridge.vault.view_answer',
        'contract_version': 'assistant-bootstrap-v1',
    }}
    assert response.content_type == 'application/json'
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['Pragma'] == 'no-cache'
    assert b'PRIVATE-CONFIG-CANARY' not in response.data
    assert B.encode() not in response.data
    assert site.rows == before
    assert all(entry[0] in {'read', 'get_value'} for entry in site.trace)
    assert not site.realtime


def test_unset_bot_and_flags_default_closed(site, bootstrap):
    endpoint, _ = bootstrap
    for name in (*FLAGS, 'assistant_service_bot'):
        site.f.conf.pop(name, None)
    payload = endpoint().get_json()['message']
    assert payload['service_bot'] is None
    assert payload['enabled'] == dict.fromkeys(('generation', 'general_answer', 'view', 'wake'), False)
    assert not any(entry[:2] == ('doc', 'Raven Bot') for entry in site.trace)


@pytest.mark.parametrize('name', FLAGS)
def test_invalid_flag_returns_generic_denial(site, bootstrap, name):
    site.f.conf[name] = 'true'
    with pytest.raises(PermissionError, match='^Assistant is not authorized$'):
        bootstrap[0]()


@pytest.mark.parametrize('change', ['principal', 'courses', 'unenrolled', 'foreign_enrollment',
                                  'malformed_principals', 'malformed_courses'])
def test_pilot_out_of_scope(site, bootstrap, change):
    if change == 'principal':
        site.f.conf['assistant_pilot_principals'] = [B]
    elif change == 'courses':
        site.f.conf['assistant_pilot_courses'] = []
    elif change == 'unenrolled':
        del site.rows['LMS Enrollment']['enrollment-a']
    elif change == 'foreign_enrollment':
        site.rows['LMS Enrollment']['enrollment-a']['course'] = 'other-course'
    elif change == 'malformed_principals':
        site.f.conf['assistant_pilot_principals'] = A
    else:
        site.f.conf['assistant_pilot_courses'] = 'C'
    assert bootstrap[0]().get_json()['message']['pilot'] == {'in_scope': False}


def test_pilot_queries_only_calling_students_enrollments(site, bootstrap, monkeypatch):
    original = site.f.get_all
    reads = []

    def get_all(doctype, **kwargs):
        if doctype == 'LMS Enrollment':
            assert kwargs['filters'] == {'member': A, 'course': 'C'}
            assert kwargs['fields'] == ['member', 'course']
            reads.append(doctype)
        return original(doctype, **kwargs)

    monkeypatch.setattr(site.f, 'get_all', get_all)
    assert bootstrap[0]().get_json()['message']['pilot'] == {'in_scope': True}
    assert reads == ['LMS Enrollment']


@pytest.mark.parametrize('user', ['Guest', 'Administrator', '', None])
def test_unauthenticated_or_builtin_accounts_denied_before_reads(site, bootstrap, user):
    site.f.session.user = user
    with pytest.raises(PermissionError, match='^Assistant is not authorized$'):
        bootstrap[0]()
    assert site.trace == []


@pytest.mark.parametrize('change', ['system_user', 'staff', 'disabled', 'removed_role', 'missing_student'])
def test_shared_student_eligibility_is_enforced(site, bootstrap, change):
    if change == 'system_user':
        site.rows['User'][A]['user_type'] = 'System User'
    elif change == 'staff':
        site.rows['Has Role']['staff'] = {'parent': A, 'parenttype': 'User', 'role': 'Instructor'}
    elif change == 'disabled':
        site.rows['User'][A]['enabled'] = 0
    elif change == 'removed_role':
        del site.rows['Has Role']['role-a']
    else:
        site.f.conf['raven_chat_bridge_require_student_record'] = True
    with pytest.raises(PermissionError, match='^Assistant is not authorized$'):
        bootstrap[0]()


@pytest.mark.parametrize('account', ['eligible_student', 'Guest', 'staff', 'system'])
def test_frappe_api_key_authentication_preserves_student_eligibility(site, bootstrap, account):
    # Frappe authenticates the user API key before dispatching the RPC; this
    # offline fixture represents that resolved session identity.
    site.f.request = types.SimpleNamespace(headers={'Authorization': 'token user-key:user-secret'})
    if account == 'eligible_student':
        response = bootstrap[0]()
        assert response.get_json()['message']['service_bot'] == 'university-bot'
        assert response.headers['Cache-Control'] == 'no-store'
        return
    if account == 'Guest':
        site.f.session.user = 'Guest'
    elif account == 'staff':
        site.rows['Has Role']['staff'] = {'parent': A, 'parenttype': 'User', 'role': 'Instructor'}
    else:
        site.rows['User'][A]['user_type'] = 'System User'
    with pytest.raises(PermissionError, match='^Assistant is not authorized$'):
        bootstrap[0]()
