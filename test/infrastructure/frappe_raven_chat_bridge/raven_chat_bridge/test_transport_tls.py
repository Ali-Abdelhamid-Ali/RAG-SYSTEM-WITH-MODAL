# ruff: noqa: F811 -- pytest fixture injection shares the imported fixture name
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


from bridge.tests.v2_double import site as native_site  # noqa: F401, E402


@pytest.mark.parametrize('outcome', [301, 302, 307, 'tls_failure'])
def test_requests_scoped_trust_no_redirect_no_tls_fallback(native_site, monkeypatch, tmp_path, outcome):
    target = importlib.import_module('raven_chat_bridge.transport')
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    path = bundle(tmp_path)
    native_site.f.conf['raven_chat_bridge_ca_bundle'] = path
    monkeypatch.setattr(auth, 'signed_headers', lambda **kw: {})
    monkeypatch.setattr(auth, 'service_purpose', lambda value: value)
    monkeypatch.setattr(auth, 'verify_response', lambda **kw: None)
    calls = []
    class Response:
        status_code = outcome
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def iter_content(self, **kw):
            yield b'{"contract":"assistant-v2","code":"unavailable","request_id":"r1","retryable":true}'
    def request(*args, **kw):
        assert native_site.trace[-1] == ('close',)
        assert kw['verify'] == path and kw['allow_redirects'] is False
        calls.append(1)
        if outcome == 'tls_failure': raise requests.exceptions.SSLError('private upstream detail')
        return Response()
    monkeypatch.setattr(requests, 'request', request)
    with pytest.raises((ValueError, requests.exceptions.SSLError)):
        target._request('POST', 'https://rag.invalid/v2/bridge/control', b'{}', 'jobs', 'owner', 'channel', content_type='application/json')
    assert calls == [1]


def test_invalid_ca_prevents_any_http_attempt(native_site, monkeypatch, tmp_path):
    target = importlib.import_module('raven_chat_bridge.transport')
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    native_site.f.conf['raven_chat_bridge_ca_bundle'] = str(tmp_path / 'missing')
    monkeypatch.setattr(auth, 'signed_headers', lambda **kw: {})
    monkeypatch.setattr(auth, 'service_purpose', lambda value: value)
    monkeypatch.setattr(requests, 'request', lambda *a, **kw: pytest.fail('invalid CA sent HTTP'))
    with pytest.raises(requests.exceptions.SSLError):
        target._request('POST', 'https://rag.invalid/v2/bridge/control', b'{}', 'jobs', 'owner', 'channel', content_type='application/json')


def test_all_http_calls_use_verified_tls_and_no_redirects():
    count = 0
    for path in (BRIDGE / 'raven_chat_bridge').glob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and ast.unparse(node.func) == 'requests.request':
                options = {kw.arg: kw.value for kw in node.keywords}
                assert ast.unparse(options['verify']) == 'bridge_tls_verify()'
                assert ast.literal_eval(options['allow_redirects']) is False
                count += 1
    assert count == 1


def test_both_actual_wheels_contain_transport_module(tmp_path):
    import subprocess
    import zipfile

    root = BRIDGE.parents[1]
    for kind in ('root', 'nested'):
        source = tmp_path / kind
        source.mkdir()
        if kind == 'root':
            from tools.release.export_app_repo import PROVENANCE, export_app, parse_provenance
            revision = export_app(root, source / 'export', worktree=True)
            shutil.copytree(source / 'export', source, dirs_exist_ok=True)
            shutil.rmtree(source / 'export')
            destination = source
        else:
            destination = source
        if kind == 'nested':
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
            if kind == 'root':
                expected_runtime.add(PROVENANCE)
                assert parse_provenance(wheel.read(PROVENANCE), PROVENANCE) == revision
            assert set(runtime) == expected_runtime
            assert "raven_chat_bridge/native_feedback.py" in expected_runtime
            assert "raven_chat_bridge/browser_submit.py" in expected_runtime
