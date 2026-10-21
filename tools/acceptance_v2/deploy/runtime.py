"""Executable composition for operator Collectors; no web-side mutations."""
from __future__ import annotations

import argparse
import base64
import json
import signal
import sys
from types import SimpleNamespace

from scr.exchange.collector_store import AUTHORITIES, CollectorStore
from scr.exchange.observations import HOOKS
from scr.gpu_modal.gateway.acceptance import AdapterRefused, private_bytes, require
from tools.acceptance_v2.deploy.adapters import DeploymentAdapters
from tools.acceptance_v2.operator_collectors import OperatorRun


def commissioned_hooks(*, adapters, smoke):
    """Inventory only, after real per-hook commissioning smoke probes.

    A dry-run can test every attachment with fakes. It never declares a live
    release accepted. API reads still require real signed outcome records.
    """
    require(set(adapters) == set(HOOKS) == set(smoke))
    require(all(adapters[name] is not None and smoke[name] is True for name in HOOKS))
    return {'schema_version': 2, 'commissioned_hooks': list(HOOKS), 'production_accepted': False}


def configured_operator(config):
    keys = json.loads(private_bytes(config['observer_private_key_file']))
    public = json.loads(private_bytes(config['observer_public_key_file']))
    # One authority per process/container. Network and Modal run separately.
    require(len(keys) == 1 and set(keys).issubset(AUTHORITIES.values()))
    store = CollectorStore.for_operator(config['observations_directory'],
        {role: base64.b64decode(value, validate=True) for role, value in keys.items()},
        public_keys={role: base64.b64decode(value, validate=True) for role, value in public.items()},
        release_commit=config['release_commit'])
    b = config['binding']
    return OperatorRun(run_id=config['run_id'], approved_bindings=config.get('approved_bindings', [b]), store=store,
        principal=SimpleNamespace(site=b['site'], owner_user_id=b['owner_pseudonym'], channel_id=b['channel_id']),
        expires_at_ms=config['expires_at_ms'])


def main():
    def terminate(_signum, _frame):
        raise AdapterRefused()
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('--operation', required=True, choices=['record', 'network', 'modal', 'fault', 'restart', 'hygiene', 'purge', 'bind-file'])
    parser.add_argument('--input')
    args = parser.parse_args()
    try:
        config = json.loads(private_bytes(args.config))
        operator = configured_operator(config)
        adapter = DeploymentAdapters(operator, config, args.action)
        data = json.loads(private_bytes(args.input)) if args.input else {}
        if args.operation in {'modal', 'network', 'hygiene', 'bind-file', 'fault'}:
            result = {'modal': adapter.modal, 'network': adapter.network, 'hygiene': adapter.hygiene, 'bind-file': adapter.bind_file, 'fault': adapter.fault}[args.operation](data)
        else:
            result = {'record': adapter.record, 'restart': adapter.restart, 'purge': adapter.purge}[args.operation]()
        # Hygiene inputs include raw nonces/identities, but results are already
        # minimized by OperatorRun. Never print the input or private config.
        print(json.dumps(result))
    except Exception:  # noqa: BLE001 -- operator boundary must suppress provider/SQL/command diagnostics
        print('acceptance_adapter_refused', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
