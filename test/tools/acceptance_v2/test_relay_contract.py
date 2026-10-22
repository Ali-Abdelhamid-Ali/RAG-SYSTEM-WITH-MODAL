"""Real nested argv through every commissioned transport, without native writes."""
import ast
import base64
import copy
import hashlib
import json
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from scr.gpu_modal.gateway.acceptance import AdapterRefused
from test.tools.acceptance_v2.test_deployment_adapters import RESOURCE, RUN, B, Setup, private
from tools.acceptance_v2.deploy.controllers import Bench, bench_command
from tools.acceptance_v2.deploy.kwargs_contract import JSON, PYTHON_LITERAL, KwargsRefused, TransportFailure, decode, encode
from tools.acceptance_v2.deploy.native_approval_relay import bench_tail, relay
from tools.acceptance_v2.deploy.native_rpc import dispatch, reply
from tools.acceptance_v2.deploy.native_rpc_client import call
from tools.acceptance_v2.deploy.native_rpc_server import serve
from tools.acceptance_v2.deploy.relays import TRANSPORTS, approval_configuration, configuration, native_bundle
from tools.acceptance_v2.deploy.runtime import DeleteBench

NESTED = {'yes': True, 'no': False, 'missing': None, 'nested': [{'labels': ['عربي', '"\\\n', True, None]}, 4, 1.25]}


@pytest.fixture
def native(tmp_path, monkeypatch, request):
    # Unix socket paths and kernel shebangs have platform length/space limits.
    tmp_path = Path(tempfile.mkdtemp(dir='/tmp', prefix='relay-contract-'))
    request.addfinalizer(lambda: shutil.rmtree(tmp_path))
    setup = Setup(tmp_path)
    approval = setup.approve('install', parameters={'pdf_sha256': 'a' * 64, 'lesson': 'lesson-a'})
    # Linux production uses OpenSSL Ed25519; macOS LibreSSL lacks it. This
    # offline executable verifies the same DER/frame/signature with cryptography.
    openssl = tmp_path / 'openssl'
    verifier = tmp_path / 'verify.py'
    openssl.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(verifier)) + ' "$@"\n')
    verifier.write_text(
        'import sys\nfrom pathlib import Path\nfrom cryptography.hazmat.primitives.serialization import load_der_public_key\n'
        'a=sys.argv\nload_der_public_key(Path(a[a.index("-inkey")+1]).read_bytes()).verify('
        'Path(a[a.index("-sigfile")+1]).read_bytes(),Path(a[a.index("-in")+1]).read_bytes())\n')
    openssl.chmod(0o700)
    bench = tmp_path / 'bench.py'
    bench.write_text('import ast,json,sys\n'
        'assert sys.argv[1]=="execute" and sys.argv[3]=="--kwargs" and len(sys.argv)==5\n'
        'kw=eval(sys.argv[4])\nassert kw==ast.literal_eval(sys.argv[4])\nprint(json.dumps(kw))\n')
    config = {'run_id': RUN, 'site': B['site'], 'owner_a': B['owner_pseudonym'], 'channel_a': B['channel_id'],
        'lesson': 'lesson-a', 'public_key_file': setup.public_file,
        'public_sha256': hashlib.sha256(base64.b64decode(Path(setup.public_file).read_bytes())).hexdigest(),
        'state_directory': str(setup.dirs['state']), 'temporary_directory': str(tmp_path),
        'bench_prefix': [sys.executable, str(bench)], 'supervisor_program': 'ai_chat', 'openssl': str(openssl)}
    registration = private(tmp_path / 'registration.json', config)
    (tmp_path / 'rpc-claims').mkdir(mode=0o700)
    (tmp_path / 'private').mkdir(mode=0o700)
    private(tmp_path / 'private' / 'run.json', {'run_id': RUN})
    # Exercise exactly the installable source bundle, without importing scr on
    # the native side. This catches missing helper files in commissioning.
    bundle = native_bundle()
    install = tmp_path / 'installed'
    for name, raw in bundle['files'].items():
        path = install / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        assert hashlib.sha256(raw).hexdigest() == bundle['sha256'][name]
    monkeypatch.setenv('PYTHONPATH', str(install))
    monkeypatch.chdir(install)  # -m must resolve the installed bundle, not the repository cwd.
    kwargs = {'run_id': RUN, 'file_id': 'synthetic-file', 'pdf_sha256': 'a' * 64, 'resource': {**RESOURCE, 'transport_probe': NESTED}}
    return SimpleNamespace(setup=setup, config=config, item=approval.item, kwargs=kwargs, root=tmp_path,
        rpc={'run_id': RUN, 'local_root': str(tmp_path), 'registration_file': registration, 'python': sys.executable},
        action=tmp_path / 'approval-install.json')


@pytest.mark.parametrize('transport', sorted(TRANSPORTS))
def test_real_nested_round_trip_for_every_commissioned_transport(native, transport):
    cfg = configuration(native.config['bench_prefix'], transport=transport)
    if transport == 'native-approval-rpc':
        def invoke(argv):
            frame = {'request_id': 'd' * 32, 'item': native.item, 'tail': argv}
            return reply(json.dumps(dispatch(frame, native.rpc)), request_id=frame['request_id']).encode()
        bench = Bench([], kwargs_format=cfg['bench_kwargs_format'], invoke=invoke)
    else:
        cls = DeleteBench if transport == 'delete-bench-execute' else Bench
        bench = cls(cfg['bench_prefix'], kwargs_format=cfg['bench_kwargs_format'])
    assert bench.call('bind_resource', **native.kwargs) == native.kwargs


def test_full_operator_socket_rpc_and_native_approval_subprocess_round_trip(native):
    directory = native.root / 'native-rpc'
    directory.mkdir(mode=0o700)
    errors = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(directory / 'control.sock'))
        server.listen(1)
        server.settimeout(20)
        def work():
            try:
                connection, _ = server.accept()
                with connection, connection.makefile('rb') as stream:
                    result = dispatch(json.loads(stream.readline(65537)), native.rpc)
                    connection.sendall(json.dumps(result).encode() + b'\n')
            except Exception as exc:  # noqa: BLE001 -- transfer worker failure to the test thread
                errors.append(exc)
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        cfg = approval_configuration(root=native.root, action=native.action)
        try:
            assert Bench(cfg['bench_prefix'], kwargs_format=cfg['bench_kwargs_format']).call('bind_resource', **native.kwargs) == native.kwargs
        finally:
            worker.join(timeout=25)
    assert not worker.is_alive() and not errors


@pytest.mark.parametrize('method', sorted(Bench.METHODS))
def test_approval_methods_convert_json_to_literals_with_fixed_action_policy(native, method):
    action = copy.deepcopy(native.item['action'])
    operations = {'bind_resource': 'install', 'purge_vaults': 'purge', 'redeliver': 'lifecycle',
        'release_fault': 'failure', 'release_recording': 'modal_execution'}
    action['operation'] = operations[method]
    if method == 'bind_resource':
        kwargs = native.kwargs
    elif method in {'release_fault', 'release_recording'}:
        kwargs = {'run_id': RUN, 'binding': B}
        action['parameters'] = {}
    elif method == 'redeliver':
        kwargs = {'run_id': RUN, 'source_id': B['source_id'], 'source_revision': B['source_revision']}
    else:
        kwargs = {'run_id': RUN}
        action['parameters'] = {'resource': RESOURCE}
    tail = ['execute', 'raven_chat_bridge.commissioning.' + method, '--kwargs', encode(kwargs, contract=JSON)]
    converted = bench_tail(tail, action=action, config=native.config)
    assert converted[:3] == tail[:3] and ast.literal_eval(converted[3]) == kwargs
    tail[-1] = encode(kwargs, contract=PYTHON_LITERAL)
    with pytest.raises(TransportFailure, match='kwargs_json_required') as failure:
        bench_tail(tail, action=action, config=native.config)
    assert failure.value.side_effects == 'none'


@pytest.mark.parametrize('contract,other,reason', [(JSON, PYTHON_LITERAL, 'kwargs_json_required'),
    (PYTHON_LITERAL, JSON, 'kwargs_python_literal_required')])
def test_wrong_encoding_and_double_encoded_objects_are_rejected(contract, other, reason):
    with pytest.raises(KwargsRefused, match=reason):
        decode(encode(NESTED, contract=other), contract=contract)
    with pytest.raises(KwargsRefused, match='kwargs_object_required'):
        decode(json.dumps(encode(NESTED, contract=JSON)), contract=JSON)


def test_missing_or_unknown_sender_contract_cannot_guess_from_executable():
    with pytest.raises(TypeError): Bench(['native_approval_relay.py'])
    with pytest.raises(AdapterRefused): Bench(['bench'], kwargs_format='auto')


@pytest.mark.parametrize('change', ['signature', 'run', 'operation', 'kwargs', 'unknown-method'])
def test_approval_refuses_before_bench_dispatch_without_exposing_data(native, change):
    item = copy.deepcopy(native.item)
    tail = ['execute', 'raven_chat_bridge.commissioning.bind_resource', '--kwargs', encode(native.kwargs, contract=JSON)]
    if change == 'signature': item['signature'] = base64.b64encode(b'0' * 64).decode()
    if change == 'run': item['action']['run_id'] = 'e' * 32
    if change == 'operation': item['action']['operation'] = 'failure'
    if change == 'kwargs': tail[-1] = repr(native.kwargs)
    if change == 'unknown-method': tail[1] += '_other'
    calls = []
    def invoke(argv, **kwargs):
        calls.append(argv)
        return subprocess.run(argv, **kwargs)
    with pytest.raises(TransportFailure) as failure:
        relay(native.config, item, tail, invoke=invoke)
    assert failure.value.side_effects == 'none'
    assert not any(argv[:2] == native.config['bench_prefix'] for argv in calls)
    assert 'transport_probe' not in str(failure.value)


def test_rpc_preserves_precise_no_dispatch_failure_and_uses_fresh_request_ids(native):
    request = {'request_id': 'd' * 32, 'item': native.item,
        'tail': ['execute', 'raven_chat_bridge.commissioning.bind_resource', '--kwargs', repr(native.kwargs)]}
    result = dispatch(request, native.rpc)
    assert result['failure'] == TransportFailure('kwargs_json_required', side_effects='none').envelope()
    assert not list((native.root / 'rpc-claims').iterdir())
    request['tail'][-1] = encode(native.kwargs, contract=JSON)
    assert dispatch(request, native.rpc)['returncode'] == 0
    assert dispatch(request, native.rpc)['returncode'] == 1  # Request replay is never a mutation retry.


def test_socket_connect_failure_is_safe_but_invalid_reply_is_ambiguous(native):
    with pytest.raises(TransportFailure) as failure:
        call(native.root, native.action, ['execute', 'raven_chat_bridge.commissioning.bind_resource', '--kwargs', encode(native.kwargs, contract=JSON)])
    assert failure.value.side_effects == 'none'
    with pytest.raises(TransportFailure) as failure:
        reply('{"private":"SECRET"}', request_id='d' * 32)
    assert failure.value.side_effects == 'unknown' and str(failure.value) == 'rpc_response_invalid'


def test_wrapper_nonzero_with_closed_failure_survives_bench_command():
    failure = TransportFailure('kwargs_json_required', side_effects='none')
    with pytest.raises(TransportFailure) as caught:
        bench_command([sys.executable, '-c', 'import sys; print(sys.argv[1]); sys.exit(1)', json.dumps(failure.envelope())])
    assert caught.value.reason == failure.reason and caught.value.side_effects == 'none'
    with pytest.raises(TransportFailure) as caught:
        bench_command([sys.executable, '-c', 'import sys; print("SECRET"); sys.exit(1)'])
    assert caught.value.side_effects == 'unknown' and 'SECRET' not in str(caught.value)


def test_native_stdio_server_is_bounded_and_returns_no_unsigned_ready_claim(native):
    from io import BytesIO
    native.rpc['expires_at_ms'] = native.item['action']['expires_at_ms']
    request = {'request_id': 'd' * 32, 'item': native.item,
        'tail': ['execute', 'raven_chat_bridge.commissioning.bind_resource', '--kwargs', repr(native.kwargs)]}
    destination = BytesIO()
    serve(native.rpc, BytesIO(json.dumps(request).encode() + b'\n'), destination)
    assert json.loads(destination.getvalue())['failure']['reason'] == 'kwargs_json_required'
    destination = BytesIO()
    serve(native.rpc, BytesIO(b'x' * 65537), destination)
    assert destination.getvalue() == b''
