"""Behavioral coverage for bridge-only TLS trust."""
import ast
import importlib
import shutil
import sys
import types
from pathlib import Path

import certifi
import pytest
import requests

BRIDGE = Path(__file__).resolve().parents[4] / 'infrastructure/frappe_raven_chat_bridge'


def module(monkeypatch):
    for name in tuple(sys.modules):
        if name == 'raven_chat_bridge' or name.startswith('raven_chat_bridge.'):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType('frappe')
    frappe.conf = {}
    frappe.ValidationError = ValueError
    frappe.whitelist = lambda **kwargs: lambda fn: fn
    monkeypatch.setitem(sys.modules, 'frappe', frappe)
    monkeypatch.syspath_prepend(str(BRIDGE))
    return importlib.import_module('raven_chat_bridge.transport_tls')


def bundle(tmp_path):
    path = tmp_path / "bridge CA's trust.pem"
    shutil.copyfile(certifi.where(), path)
    return str(path)


def test_default_and_none_verify(monkeypatch):
    tls = module(monkeypatch)
    assert tls.bridge_tls_verify() is True
    tls.frappe.conf['raven_chat_bridge_ca_bundle'] = None
    assert tls.bridge_tls_verify() is True


@pytest.mark.parametrize('value', [True, False, '', 'relative.pem', '/missing/bridge.pem', '\x00/path', '/path\n', 123])
def test_invalid_config_is_safe_and_closed(monkeypatch, value):
    tls = module(monkeypatch)
    tls.frappe.conf['raven_chat_bridge_ca_bundle'] = value
    with pytest.raises(requests.exceptions.SSLError) as error:
        tls.bridge_tls_verify()
    assert str(error.value) == 'Raven bridge TLS configuration is invalid'
    assert error.value.__cause__ is None


def test_malformed_ca_and_directory(monkeypatch, tmp_path):
    tls = module(monkeypatch)
    path = tmp_path / 'private-path.pem'
    path.write_text('not a certificate')
    for value in (str(path), str(tmp_path)):
        tls.frappe.conf['raven_chat_bridge_ca_bundle'] = value
        with pytest.raises(requests.exceptions.SSLError, match='^Raven bridge TLS configuration is invalid$'):
            tls.bridge_tls_verify()


def test_spaces_apostrophe_valid_bundle(monkeypatch, tmp_path):
    tls = module(monkeypatch)
    monkeypatch.setattr(requests, 'request', requests.api.request)
    path = bundle(tmp_path)
    tls.frappe.conf['raven_chat_bridge_ca_bundle'] = path
    assert tls.bridge_tls_verify() == path


@pytest.mark.parametrize('configured', [False, True])
@pytest.mark.parametrize('outcome', [301, 302, 307, 'tls_failure'])
def test_requests_scoped_trust_no_redirect_no_tls_fallback(monkeypatch, tmp_path, configured, outcome):
    tls = module(monkeypatch)
    monkeypatch.setattr(requests, 'request', requests.api.request)
    path = bundle(tmp_path) if configured else True
    if configured:
        tls.frappe.conf['raven_chat_bridge_ca_bundle'] = path
    events = importlib.import_module('raven_chat_bridge.events')
    monkeypatch.setattr(events, '_service_url', lambda: 'https://api.example.invalid')
    monkeypatch.setattr(events, '_outbound_headers', lambda **kwargs: {})
    calls = []

    def send(self, request, **kwargs):
        calls.append(request.url)
        assert kwargs['verify'] == path
        assert kwargs['allow_redirects'] is False
        if outcome == 'tls_failure':
            raise requests.exceptions.SSLError('private upstream detail')
        response = requests.Response()
        response.status_code = outcome
        response.headers['Location'] = 'https://other.example.invalid'
        response.request = request
        return response

    monkeypatch.setattr(requests.Session, 'send', send)
    with pytest.raises(ValueError) as error:
        events._service_json('get', '/v1/raven/jobs/status')
    assert len(calls) == 1
    assert 'private upstream' not in str(error.value)


def test_all_http_calls_pass_verify_and_disable_redirects():
    count = 0
    for name in ('events', 'library_actions', 'lms_sync_notify', 'identity_retirement'):
        tree = ast.parse((BRIDGE / 'raven_chat_bridge' / f'{name}.py').read_text())
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id == 'requests' and call.func.attr in {'post', 'request'}:
                args = {arg.arg: arg.value for arg in call.keywords}
                assert isinstance(args['verify'], ast.Call) and args['verify'].func.id == 'bridge_tls_verify'
                assert isinstance(args['allow_redirects'], ast.Constant) and args['allow_redirects'].value is False
                count += 1
    assert count == 4  # Dynamic fifth site exercised through Session.send above.


def test_root_and_nested_packaging_include_module():
    link = BRIDGE.parents[1] / 'raven_chat_bridge/transport_tls.py'
    assert link.is_symlink()
    assert link.resolve() == (BRIDGE / 'raven_chat_bridge/transport_tls.py').resolve()
    from setuptools import find_packages
    assert 'raven_chat_bridge' in find_packages(str(BRIDGE))


@pytest.mark.parametrize('site', ['events', 'library_actions', 'lms_sync_notify', 'identity_retirement'])
@pytest.mark.parametrize('outcome', [301, 302, 307, 'tls_failure'])
def test_direct_sites_use_real_requests_scoped_ca_and_no_redirect(monkeypatch, tmp_path, site, outcome):
    tls = module(monkeypatch)
    monkeypatch.setattr(requests, 'request', requests.api.request)
    path = bundle(tmp_path)
    tls.frappe.conf['raven_chat_bridge_ca_bundle'] = path
    tls.frappe.local = types.SimpleNamespace(site='fixture.invalid')
    target = importlib.import_module('raven_chat_bridge.' + site)
    monkeypatch.setattr(target, '_service_url', lambda: 'https://api.example.invalid')
    calls = []

    def send(self, request, **kwargs):
        calls.append(request.url)
        assert kwargs['verify'] == path
        assert kwargs['allow_redirects'] is False
        if outcome == 'tls_failure':
            raise requests.exceptions.SSLError('private upstream')
        response = requests.Response()
        response.status_code = outcome
        response.headers['Location'] = 'https://other.example.invalid'
        response.request = request
        return response

    monkeypatch.setattr(requests.Session, 'send', send)
    if site == 'events':
        monkeypatch.setattr(target, '_source_revision_is_current', lambda *args: True)
        monkeypatch.setattr(target, '_authorized_request', lambda *args: object())
        monkeypatch.setattr(target, '_increment_handoff_attempts', lambda *args, **kwargs: 1)
        monkeypatch.setattr(target, 'source_library_selection', lambda source: None)
        monkeypatch.setattr(target, '_batch_image_attachment_id', lambda *args, **kwargs: None)
        monkeypatch.setattr(target, '_outbound_headers', lambda **kwargs: {})
        monkeypatch.setattr(target, '_mark_retryable', lambda *args, **kwargs: None)
        target.frappe.get_doc = lambda *args: types.SimpleNamespace()
        target.call_chat_service(channel_id='thread-1', user='student@example.invalid', question_id='question-1', question='fixture')
    else:
        monkeypatch.setattr(target, 'signed_headers', lambda **kwargs: {})
        if site == 'library_actions':
            with pytest.raises(ValueError):
                target._api_json('GET', '/v1/library/courses', user='student@example.invalid', channel_id='thread-1')
        elif site == 'lms_sync_notify':
            monkeypatch.setattr(target, 'lms_sync_notify_enabled', lambda: True)
            target.post_lms_sync_notice(notice={'doctype': 'Course Lesson', 'name': 'lesson-1', 'event': 'update', 'modified': '2026-10-12T09:30:00.000000Z'})
        else:
            monkeypatch.setattr(target, 'retirement_confirmation_enabled', lambda: True)
            target.post_retirement_confirmation(user_id='student@example.invalid', confirmation_reference=target.confirmation_reference())
    assert len(calls) == 1


def test_invalid_ca_prevents_any_http_attempt(monkeypatch, tmp_path):
    tls = module(monkeypatch)
    bad = tmp_path / 'private malformed.pem'
    bad.write_text('malformed CA')
    tls.frappe.conf['raven_chat_bridge_ca_bundle'] = str(bad)
    events = importlib.import_module('raven_chat_bridge.events')
    monkeypatch.setattr(events, '_service_url', lambda: 'https://api.example.invalid')
    monkeypatch.setattr(events, '_outbound_headers', lambda **kwargs: {})
    monkeypatch.setattr(requests.Session, 'send', lambda *args, **kwargs: pytest.fail('invalid CA must prevent transport'))
    with pytest.raises(ValueError, match='^Raven chat service is unavailable$'):
        events._service_json('get', '/v1/raven/jobs/status')


def test_both_actual_wheels_contain_transport_module(tmp_path):
    import subprocess
    import tomllib
    import zipfile

    root = BRIDGE.parents[1]
    for kind in ('root', 'nested'):
        source = tmp_path / kind
        source.mkdir()
        if kind == 'root':
            shutil.copy2(root / 'pyproject.toml', source / 'pyproject.toml')
            config=tomllib.loads((root/'pyproject.toml').read_text())
            package_root=config['tool']['setuptools']['package-dir']['']
            destination = source / package_root
        else:
            destination = source
        shutil.copytree(BRIDGE, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__', '*.egg-info', 'build'))
        output = source / 'dist'
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-c', 'from setuptools.build_meta import build_wheel; build_wheel("dist")'],
            cwd=source, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, 'local wheel build failed'
        wheels = list(output.glob('*.whl'))
        assert len(wheels) == 1
        with zipfile.ZipFile(wheels[0]) as wheel:
            assert wheel.read('raven_chat_bridge/transport_tls.py') == (BRIDGE / 'raven_chat_bridge/transport_tls.py').read_bytes()
            runtime = [name for name in wheel.namelist() if name.startswith('raven_chat_bridge/') and name.endswith('.py')]
            expected_runtime = {"raven_chat_bridge/" + path.relative_to(BRIDGE / "raven_chat_bridge").as_posix()
                                for path in (BRIDGE / "raven_chat_bridge").rglob("*.py") if "__pycache__" not in path.parts}
            assert set(runtime) == expected_runtime
            assert "raven_chat_bridge/native_feedback.py" in expected_runtime
            assert "raven_chat_bridge/browser_submit.py" in expected_runtime
