"""Operator-local Unix socket client; passes JSON kwargs unchanged."""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path

from tools.acceptance_v2.deploy.kwargs_contract import KwargsRefused, TransportFailure
from tools.acceptance_v2.deploy.native_approval_relay import private
from tools.acceptance_v2.deploy.native_rpc import MAXIMUM, reply, tail_contract


def call(root, action_file, tail):
    tail_contract(tail)
    root = Path(root)
    item = json.loads(private(action_file))
    run = json.loads(private(root / 'private' / 'run.json'))
    if item['action']['run_id'] != run['run_id']:
        raise TransportFailure('native_approval_refused', side_effects='none')
    identity = os.urandom(16).hex()
    request = json.dumps({'request_id': identity, 'item': item, 'tail': tail}).encode() + b'\n'
    if len(request) > 65536:
        raise TransportFailure('rpc_response_invalid', side_effects='none')
    sent = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(115)
            connection.connect(str(root / 'native-rpc' / 'control.sock'))
            # A failed/partial send cannot attest that native dispatch did not run.
            sent = True
            connection.sendall(request)
            raw = bytearray()
            while not raw.endswith(b'\n'):
                part = connection.recv(65536)
                if not part or len(raw) + len(part) > MAXIMUM:
                    raise TransportFailure('rpc_response_invalid')
                raw.extend(part)
        return reply(raw, request_id=identity)
    except OSError:
        raise TransportFailure('rpc_unavailable', side_effects='unknown' if sent else 'none') from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('tail', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        sys.stdout.write(call(args.root, args.action, args.tail))
        return 0
    except KwargsRefused as exc:
        failure = TransportFailure(str(exc), side_effects='none')
    except TransportFailure as exc:
        failure = exc
    except Exception:  # noqa: BLE001 -- no local private diagnostics
        failure = TransportFailure('rpc_failed')
    print(json.dumps(failure.envelope()))
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
