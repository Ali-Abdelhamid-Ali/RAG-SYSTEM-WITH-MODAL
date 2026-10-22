"""Content-free RPC failures survive wrappers without asserting safe replay.

The existing ERP-initiated SSH stdio channel carries these frames. Its Unix
socket is operator-local; this module opens no inbound native/RAG endpoint.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from tools.acceptance_v2.deploy.kwargs_contract import JSON, KwargsRefused, TransportFailure, decode, rpc_failure
from tools.acceptance_v2.deploy.native_approval_relay import private

MAXIMUM = 6_000_000


def tail_contract(tail):
    if (not isinstance(tail, list) or len(tail) > 4
        or any(type(part) is not str or len(part.encode()) > 32768 for part in tail)):
        raise TransportFailure('rpc_response_invalid', side_effects='none')
    if tail and tail[0] == 'execute':
        if len(tail) != 4 or tail[2] != '--kwargs':
            raise TransportFailure('kwargs_json_required', side_effects='none')
        # Validate without re-encoding. A second JSON dump of the argv payload
        # would silently turn the kwargs object into a quoted JSON string.
        try:
            decode(tail[3], contract=JSON)
        except KwargsRefused as exc:
            raise TransportFailure(str(exc), side_effects='none') from None


def dispatch(request, config, *, invoke=subprocess.run):
    """Native-side handler called over the existing SSH channel, once per frame."""
    identity = ''
    dispatched = False
    try:
        identity = request['request_id']
        if not isinstance(identity, str) or re.fullmatch('[a-f0-9]{32}', identity) is None:
            raise TransportFailure('rpc_response_invalid', side_effects='none')
        item, tail = request['item'], request['tail']
        if item['action']['run_id'] != config['run_id'] or re.fullmatch('[a-f0-9]{32}', item['action']['action_id']) is None:
            raise TransportFailure('native_approval_refused', side_effects='none')
        tail_contract(tail)
        root = Path(config['local_root'])
        # Requests never select a path, executable, host, or method policy.
        action_file = root / 'actions' / (item['action']['action_id'] + '.json')
        try:
            fd = os.open(action_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as stream:
                json.dump(item, stream)
        except FileExistsError:
            if json.loads(private(action_file)) != item:
                raise TransportFailure('native_approval_refused', side_effects='none') from None
        # The replay marker belongs to the request, not the action. The install
        # controller retries the same action only after an explicit no-dispatch
        # result, always with a new request ID. Never reset either ledger.
        fd = os.open(root / 'rpc-claims' / identity, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        dispatched = True
        result = invoke([config.get('python', sys.executable), '-m', 'tools.acceptance_v2.deploy.native_approval_relay',
            '--configuration', config['registration_file'], '--action', str(action_file), *tail],
            capture_output=True, text=True, timeout=95)
        if result.returncode:
            try:
                rpc_failure(json.loads(result.stdout))
            except (ValueError, UnicodeError):
                pass
            raise TransportFailure('rpc_failed')
        if len(result.stdout.encode()) > 4194304:
            raise TransportFailure('rpc_response_invalid')
        return {'request_id': identity, 'returncode': 0, 'stdout': result.stdout}
    except TransportFailure as exc:
        failure = exc
    except OSError:
        failure = TransportFailure('rpc_unavailable', side_effects='unknown' if dispatched else 'none')
    except Exception:  # noqa: BLE001 -- never return action/native diagnostics
        failure = TransportFailure('rpc_failed', side_effects='unknown' if dispatched else 'none')
    return {'request_id': identity, 'returncode': 1, 'failure': failure.envelope()}


def reply(raw, *, request_id):
    try:
        value = json.loads(raw)
        if value['request_id'] != request_id:
            raise TransportFailure('rpc_response_invalid')
        if value['returncode'] != 0:
            rpc_failure(value.get('failure'))
            raise TransportFailure('rpc_failed')
        if set(value) != {'request_id', 'returncode', 'stdout'} or type(value['stdout']) is not str:
            raise TransportFailure('rpc_response_invalid')
        return value['stdout']
    except (ValueError, KeyError, TypeError):
        raise TransportFailure('rpc_response_invalid') from None
