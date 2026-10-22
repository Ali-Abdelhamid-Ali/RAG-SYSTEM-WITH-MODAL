"""Native stdio handler for the ERP-initiated SSH transport (no listener)."""
from __future__ import annotations

import argparse
import json
import sys
import time

from tools.acceptance_v2.deploy.kwargs_contract import TransportFailure
from tools.acceptance_v2.deploy.native_approval_relay import private
from tools.acceptance_v2.deploy.native_rpc import dispatch


def serve(config, source, destination):
    while time.time_ns() // 1000000 < config['expires_at_ms'] + 180000:
        raw = source.readline(65537)
        if not raw:
            return
        if len(raw) > 65536 or not raw.endswith(b'\n'):
            return  # Never process a truncated frame or the remainder as a call.
        try:
            result = dispatch(json.loads(raw), config)
        except (ValueError, TypeError):
            result = {'request_id': '', 'returncode': 1, 'failure': TransportFailure('rpc_response_invalid', side_effects='none').envelope()}
        destination.write(json.dumps(result).encode() + b'\n')
        destination.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    serve(json.loads(private(args.config)), sys.stdin.buffer, sys.stdout.buffer)


if __name__ == '__main__':
    main()
