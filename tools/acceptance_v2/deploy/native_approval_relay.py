"""Native-only signed action relay: JSON argv in, Python-literal Bench argv out.

No RAG runtime dependencies. Commissioning installs this module and its standard
library contract module on the native operator host, never inside the Frappe app.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tools.acceptance_v2.deploy.kwargs_contract import JSON, PYTHON_LITERAL, KwargsRefused, TransportFailure, decode, encode

METHODS = {'release_fault': 'failure', 'release_recording': 'modal_execution',
    'redeliver': 'lifecycle', 'bind_resource': 'install', 'purge_vaults': 'purge',
    'prepare_orphan_adoption': 'install', 'orphan_inventory': 'install',
    'adopt_orphans': 'install', 'finish_orphan_adoption': 'install'}
DOMAIN = b'acceptance-deployment-action-v1\0'


def require(condition):
    if not condition:
        raise TransportFailure('native_approval_refused', side_effects='none')


def private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077 and info.st_size < 1048576)
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


def verify(item, config, tail, *, clock=None, invoke=subprocess.run):
    require(set(item) == {'action', 'signature'})
    action = item['action']
    require(set(action) == {'schema', 'run_id', 'operation', 'action_id', 'starts_at_ms', 'expires_at_ms', 'binding', 'parameters'})
    public = base64.b64decode(private(config['public_key_file']), validate=True)
    require(len(public) == 32 and hashlib.sha256(public).hexdigest() == config['public_sha256'])
    require(action['schema'] == 'acceptance-deployment-action-v1' and action['run_id'] == config['run_id']
        and re.fullmatch('[a-f0-9]{32}', action['action_id']))
    stamp = time.time_ns() // 1000000 if clock is None else clock
    restore = (tail == ['supervisor', 'start', config['supervisor_program']]
        and (Path(config['state_directory']) / (action['action_id'] + '.restart-started')).exists())
    require(type(action['starts_at_ms']) is int and type(action['expires_at_ms']) is int
        and action['starts_at_ms'] <= stamp and action['expires_at_ms'] <= action['starts_at_ms'] + 14400000
        and (stamp < action['expires_at_ms'] or restore and stamp < action['expires_at_ms'] + 180000))
    binding = action['binding']
    require(set(binding) == {'site', 'owner_pseudonym', 'channel_id', 'source_id', 'source_revision', 'job_id'}
        and (binding['site'], binding['owner_pseudonym'], binding['channel_id']) == (config['site'], config['owner_a'], config['channel_a'])
        and type(binding['source_revision']) is int and binding['source_revision'] > 0)
    with tempfile.TemporaryDirectory(dir=config['temporary_directory']) as temporary:
        root = Path(temporary)
        (root / 'public.der').write_bytes(bytes.fromhex('302a300506032b6570032100') + public)
        (root / 'signature').write_bytes(base64.b64decode(item['signature'], validate=True))
        (root / 'frame').write_bytes(DOMAIN + json.dumps(action, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode())
        result = invoke([config.get('openssl', '/usr/bin/openssl'), 'pkeyutl', '-verify', '-pubin', '-inkey', str(root / 'public.der'),
            '-keyform', 'DER', '-rawin', '-in', str(root / 'frame'), '-sigfile', str(root / 'signature')], capture_output=True, timeout=10)
        require(result.returncode == 0)
    return action


def bench_tail(tail, *, action, config):
    """Validate fixed method/action binding, then translate the declared format."""
    require(len(tail) == 4 and tail[0] == 'execute' and tail[2] == '--kwargs')
    method = tail[1].removeprefix('raven_chat_bridge.commissioning.')
    require(tail[1] == 'raven_chat_bridge.commissioning.' + method and METHODS.get(method) == action['operation'])
    try:
        kwargs = decode(tail[3], contract=JSON)
    except KwargsRefused as exc:
        raise TransportFailure(str(exc), side_effects='none') from None
    require(kwargs.get('run_id') == config['run_id'])
    if method in {'prepare_orphan_adoption', 'orphan_inventory', 'adopt_orphans', 'finish_orphan_adoption'}:
        extra = {'approval'} if method == 'adopt_orphans' else {'writer_evidence'} if method == 'finish_orphan_adoption' else set()
        require(set(kwargs) == {'run_id', 'expired_run_id'} | extra
            and re.fullmatch('[a-f0-9]{32}', kwargs['expired_run_id'])
            and action['parameters'] == {'orphan_adoption': kwargs['expired_run_id'], 'lesson': config['lesson']})
    elif method in {'release_fault', 'release_recording'}:
        require(set(kwargs) == {'run_id', 'binding'} and kwargs['binding'] == action['binding'] and action['parameters'] == {})
    elif method == 'redeliver':
        require(set(kwargs) == {'run_id', 'source_id', 'source_revision'}
            and (kwargs['source_id'], kwargs['source_revision']) == (action['binding']['source_id'], action['binding']['source_revision']))
    elif method == 'bind_resource':
        require(set(kwargs) == {'run_id', 'file_id', 'pdf_sha256', 'resource'}
            and action['parameters'] == {'pdf_sha256': kwargs['pdf_sha256'], 'lesson': config['lesson']}
            and kwargs['resource']['site'] == config['site'])
    else:
        require(set(kwargs) == {'run_id'} and set(action['parameters']) == {'resource'}
            and action['parameters']['resource']['site'] == config['site'])
    return [*tail[:3], encode(kwargs, contract=PYTHON_LITERAL)]


def relay(config, item, tail, *, invoke=subprocess.run):
    action = verify(item, config, tail, invoke=invoke)
    if tail == ['check']:
        return json.dumps({'signature_verified': True, 'public_sha256': config['public_sha256'], 'run_id': config['run_id']})
    if tail == ['pins-ready']:
        code = ("import frappe,json;from raven_chat_bridge.v2_models import Deployment,VersionPins;"
            "b=frappe.conf.get('assistant_manifest_pins',{});Deployment.model_validate(b['deployment']);"
            "VersionPins.model_validate(b['pins']);assert b==" + repr(config['approved_native_pin_bundle']) + ";print(json.dumps({'ok':True}))")
        argv = [*config['bench_prefix'], 'execute', 'exec(' + repr(code) + ')']
    elif len(tail) == 3 and tail[0] == 'capture-logs':
        from datetime import datetime  # noqa: PLC0415 -- native-only read path
        require(action['operation'] == 'hygiene')
        start, end = (int(datetime.fromisoformat(t.replace('Z', '+00:00')).timestamp() * 1000) for t in tail[1:])
        require(action['starts_at_ms'] <= start <= end <= min(action['expires_at_ms'], time.time_ns() // 1000000 + 1000))
        bench = config['bench_container']
        require(re.fullmatch('bench-[0-9]{4}-[0-9]{6}-erp', bench))
        argv = ['/usr/bin/docker', 'logs', '--timestamps', '--since', tail[1], '--until', tail[2], bench]
    elif len(tail) == 3 and tail[0] == 'supervisor':
        require(action['operation'] == 'lifecycle' and tail[1] in {'restart', 'start', 'status'} and tail[2] == config['supervisor_program'])
        if tail[1] == 'restart':
            fd = os.open(Path(config['state_directory']) / (action['action_id'] + '.restart-started'), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        argv = [*config['supervisor_prefix'], *tail[1:]]
    else:
        argv = [*config['bench_prefix'], *bench_tail(tail, action=action, config=config)]
    # From here onward, a failure may follow a committed native mutation.
    try:
        result = invoke(argv, capture_output=True, text=True,
            timeout=30 if tail[0] == 'capture-logs' else 40 if tail == ['pins-ready'] else 90)
        if tail == ['supervisor', 'start', config['supervisor_program']] and result.returncode == 2:
            result = invoke([*config['supervisor_prefix'], 'status', config['supervisor_program']], capture_output=True, text=True, timeout=20)
            if result.returncode or ' RUNNING ' not in result.stdout:
                raise TransportFailure('rpc_failed')
        output = result.stdout + result.stderr if tail[0] == 'capture-logs' else result.stdout
        if result.returncode or len(output.encode()) > 4194304:
            raise TransportFailure('rpc_failed')
        return output
    except OSError:
        raise TransportFailure('rpc_unavailable', side_effects='none') from None
    except subprocess.TimeoutExpired:
        raise TransportFailure('rpc_failed') from None


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--configuration', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('tail', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        output = relay(json.loads(private(args.configuration)), json.loads(private(args.action)), args.tail)
        sys.stdout.write(output)
        return 0
    except TransportFailure as exc:
        failure = exc
    except Exception:  # noqa: BLE001 -- suppress private native diagnostics
        # Unexpected exceptions cannot attest that dispatch never happened.
        failure = TransportFailure('rpc_failed')
    print(json.dumps(failure.envelope()))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
