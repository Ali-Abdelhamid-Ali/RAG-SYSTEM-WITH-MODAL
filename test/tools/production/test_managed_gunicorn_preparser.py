"""Real Gunicorn 23 ingress checks; run with its wheel and Werkzeug on PYTHONPATH."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[3]
SIGNED = '/api/method/raven_chat_bridge.lms_read.lms_catalog'
LIMIT = 98_304


@pytest.fixture
def gunicorn_path():
    if importlib.util.find_spec('gunicorn') is None:
        pytest.skip('real Gunicorn 23.0.0 must be supplied on PYTHONPATH')
    import gunicorn
    assert gunicorn.__version__ == '23.0.0'
    return os.pathsep.join([str(ROOT / 'bridge'), *sys.path])


@pytest.fixture(autouse=True)
def local_ingress_sockets():
    from pytest_socket import disable_socket, enable_socket, socket_allow_hosts
    enable_socket()
    socket_allow_hosts(['127.0.0.1'])
    try:
        yield
    finally:
        disable_socket(allow_unix_socket=True)


def exchange(port, path, headers='', body=b''):
    with socket.create_connection(('127.0.0.1', port), timeout=3) as client:
        client.sendall(f'POST {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n{headers}\r\n'.encode() + body)
        chunks = []
        while True:
            data = client.recv(65536)
            if not data:
                break
            chunks.append(data)
    return b''.join(chunks)


def launch(tmp_path, gunicorn_path, worker, preload, *, failing=False):
    # The fake native app records every call before touching its request body.
    # Rejections must leave this record completely unchanged.
    (tmp_path / 'native_probe.py').write_text('''import os
from pathlib import Path
def application(environ, start_response):
    with Path(os.environ['PROBE_CALLS']).open('a') as f:
        f.write(environ['PATH_INFO'] + '\\n')
    body = environ['wsgi.input'].read(int(environ.get('CONTENT_LENGTH') or 0))
    start_response('200 OK', [('Content-Length', str(len(body))), ('X-Native-App', 'preserved')])
    return [body]
''')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(tmp_path), gunicorn_path]),
           'PROBE_CALLS': str(tmp_path / 'calls'),
           'GUNICORN_CMD_ARGS': '--config python:raven_chat_bridge.gunicorn_config'}
    if failing:
        # Exercise the actual config hook while making the actual guard import fail.
        (tmp_path / 'native_probe.py').write_text((tmp_path / 'native_probe.py').read_text() + '''
import raven_chat_bridge.wsgi_s2s_guard as guard
def broken(*a, **kw):
    raise RuntimeError('deliberate guard initialization failure')
guard.wrap_wsgi_app = broken
''')
    command = [sys.executable, '-m', 'gunicorn', '--bind', f'127.0.0.1:{port}',
               '--workers', '1', '--worker-class', worker, '--threads', '2' if worker == 'gthread' else '1',
               '--timeout', '10', 'native_probe:application']
    if preload:
        command.append('--preload')
    log = (tmp_path / 'gunicorn.log').open('w+')
    process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=log, stderr=log)
    return process, port, log


@pytest.mark.parametrize('worker', ['sync', 'gthread'])
@pytest.mark.parametrize('preload', [False, True])
def test_real_managed_hook_limits_before_native_parser(tmp_path, gunicorn_path, worker, preload):
    process, port, log = launch(tmp_path, gunicorn_path, worker, preload)
    try:
        deadline = time.monotonic() + 10
        while True:
            if process.poll() is not None:
                log.seek(0)
                pytest.fail(log.read())
            try:
                response = exchange(port, '/native', 'Content-Length: 2\r\n', b'ok')
                break
            except ConnectionRefusedError:
                assert time.monotonic() < deadline
                time.sleep(.03)
        assert b'200 OK' in response and response.endswith(b'ok')
        assert b'X-Native-App: preserved' in response
        calls = tmp_path / 'calls'
        baseline = calls.read_text()
        # Oversized declared body is refused before reading any bytes.
        response = exchange(port, SIGNED, f'Content-Length: {LIMIT + 1}\r\n')
        assert b'413 Payload Too Large' in response
        assert calls.read_text() == baseline
        response = exchange(port, SIGNED)
        assert b'413 Payload Too Large' in response
        assert calls.read_text() == baseline
        body = b'x' * (LIMIT + 1)
        chunk = f'{len(body):x}\r\n'.encode() + body + b'\r\n0\r\n\r\n'
        response = exchange(port, SIGNED, 'Transfer-Encoding: chunked\r\n', chunk)
        assert b'413 Payload Too Large' in response
        assert calls.read_text() == baseline
        for headers, payload in [('Content-Length: 2\r\n', b'{}'),
                                 ('Transfer-Encoding: chunked\r\n', b'2\r\n{}\r\n0\r\n\r\n')]:
            response = exchange(port, SIGNED, headers, payload)
            assert b'200 OK' in response and response.endswith(b'{}')
        # Ordinary native uploads remain outside the limiter, including > limit.
        response = exchange(port, '/native', f'Content-Length: {len(body)}\r\n', body)
        assert b'200 OK' in response and response.endswith(body)
        assert calls.read_text().splitlines() == ['/native', SIGNED, SIGNED, '/native']
    finally:
        process.terminate()
        process.wait(timeout=10)
        log.close()


@pytest.mark.parametrize('worker', ['sync', 'gthread'])
@pytest.mark.parametrize('preload', [False, True])
def test_hook_initialization_error_aborts_worker_boot(tmp_path, gunicorn_path, worker, preload):
    process, port, log = launch(tmp_path, gunicorn_path, worker, preload, failing=True)
    try:
        assert process.wait(timeout=10) == 3
        log.seek(0)
        assert 'Worker failed to boot' in log.read()
        assert not (tmp_path / 'calls').exists()
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        log.close()


def test_hook_is_idempotent_and_does_not_mutate_native_application(gunicorn_path, tmp_path):
    code = '''from types import SimpleNamespace
from raven_chat_bridge.gunicorn_config import post_worker_init
from raven_chat_bridge.wsgi_s2s_guard import wrap_wsgi_app
native = lambda environ, start_response: []
worker = SimpleNamespace(wsgi=native)
post_worker_init(worker)
wrapped = worker.wsgi
assert wrapped is not native
post_worker_init(worker)
assert worker.wsgi is wrapped
assert not hasattr(native, '_raven_s2s_guard_limit')
try:
    wrap_wsgi_app(wrapped, max_body_bytes=1)
except ValueError:
    pass
else:
    raise AssertionError('conflicting limiter must fail closed')
try:
    post_worker_init(SimpleNamespace(wsgi=None))
except TypeError:
    pass
else:
    raise AssertionError('missing native app must fail closed')
'''
    subprocess.run([sys.executable, '-c', code], check=True, cwd=tmp_path, env={**os.environ, 'PYTHONPATH': gunicorn_path})


def test_environment_hook_preserves_managed_cli_settings(tmp_path, gunicorn_path):
    # --print-config does not execute post_worker_init; this checks config
    # precedence only. Real request and boot-failure tests above prove activation.
    (tmp_path / 'native_probe.py').write_text('def application(environ, start_response): return []\n')
    command = [sys.executable, '-m', 'gunicorn', '--print-config', '--workers', '3',
               '--worker-class', 'gthread', '--threads', '4', '--timeout', '97',
               '--bind', '127.0.0.1:19876', '--preload', 'native_probe:application']
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(tmp_path), gunicorn_path])}
    def settings(arguments):
        output = subprocess.check_output(command, cwd=tmp_path, env={**env, 'GUNICORN_CMD_ARGS': arguments}, text=True)
        return {key.strip(): value for line in output.splitlines() if ' = ' in line for key, value in [line.split(' = ', 1)]}
    original = settings('')
    configured = settings('--config python:raven_chat_bridge.gunicorn_config')
    changed = {key for key in original if original[key] != configured[key]}
    assert changed == {'config', 'post_worker_init'}
    assert configured['default_proc_name'] == 'native_probe:application'
    assert configured['workers'] == '3' and configured['threads'] == '4'
