"""Commissioning's reviewed transport declarations and native install bundle.

Return source bytes for the existing native installer; never install remotely,
start a service, or change the direction of the ERP-initiated SSH connection.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from tools.acceptance_v2.deploy.kwargs_contract import JSON, PYTHON_LITERAL

TRANSPORTS = {'bench-execute': PYTHON_LITERAL, 'delete-bench-execute': PYTHON_LITERAL, 'native-approval-rpc': JSON}
MODULES = ('kwargs_contract.py', 'native_approval_relay.py', 'native_rpc.py', 'native_rpc_client.py', 'native_rpc_server.py')


def configuration(prefix, *, transport):
    # No filename/argv guessing, and no legacy default for missing contracts.
    return {'bench_prefix': list(prefix), 'bench_kwargs_format': TRANSPORTS[transport]}


def approval_configuration(*, root, action, python=sys.executable):
    return configuration([python, '-m', 'tools.acceptance_v2.deploy.native_rpc_client',
        '--root', str(root), '--action', str(action)], transport='native-approval-rpc')


def native_bundle():
    root = Path(__file__).parent
    files = {'tools/acceptance_v2/deploy/' + name: (root / name).read_bytes() for name in MODULES}
    # Empty package markers keep the native install independent of backend/ML.
    for directory in ('tools', 'tools/acceptance_v2', 'tools/acceptance_v2/deploy'):
        files[directory + '/__init__.py'] = b''
    return {'files': files, 'sha256': {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()},
        'transports': dict(TRANSPORTS)}
