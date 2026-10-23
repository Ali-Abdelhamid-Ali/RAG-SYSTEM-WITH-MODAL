"""Executable composition for operator Collectors; no web-side mutations."""
from __future__ import annotations

import argparse
import base64
import json
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.database import create_session_factory
from scr.exchange.collector_store import AUTHORITIES, CollectorStore
from scr.exchange.observations import HOOKS
from scr.gpu_modal.gateway.acceptance import AdapterRefused, Journal, private_bytes, require
from scr.stores.library.tuple_schema import RetrievalRefused
from tools.acceptance_v2.deploy.adapters import DeploymentAdapters
from tools.acceptance_v2.deploy.completion import CompletionRefused, failure_envelope
from tools.acceptance_v2.deploy.controllers import Approval, Bench
from tools.acceptance_v2.deploy.install import InstallRefused
from tools.acceptance_v2.deploy.readback import evidence as vector_evidence
from tools.acceptance_v2.operator_collectors import OperatorRun
from tools.raven_linkage.client import Client, load_token


def commissioned_hooks(*, adapters, smoke):
    """Inventory only, after real per-hook commissioning smoke probes.

    A dry-run can test every attachment with fakes. It never declares a live
    release accepted. API reads still require real signed outcome records.
    """
    hooks = (*HOOKS, 'delete') if 'delete' in adapters else HOOKS
    require(set(adapters) == set(hooks) == set(smoke))
    require(all(adapters[name] is not None and smoke[name] is True for name in hooks))
    return {'schema_version': 2, 'commissioned_hooks': list(hooks), 'production_accepted': False}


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
    operator = OperatorRun(run_id=config['run_id'], approved_bindings=config.get('approved_bindings', [b]), store=store,
        principal=SimpleNamespace(site=b['site'], owner_user_id=b['owner_pseudonym'], channel_id=b['channel_id']),
        expires_at_ms=config['expires_at_ms'])
    operator.delete_principals = config.get('delete_principals', {b['owner_pseudonym']: b['channel_id']})
    operator.delete_approval_sha256 = config.get('owner_approval_sha256')
    return operator


class DeleteBench(Bench):
    METHODS = Bench.METHODS | {'commission_delete', 'purge_delete_vaults'}


class DeleteRuntime:
    """Two authority-local processes share signed files, never native credentials."""
    def __init__(self, operator, configuration, action_file):
        self.operator, self.config = operator, configuration
        self.approval = Approval(action_file, configuration['public_key_file'], operation='install',
            run_id=operator.run_id, binding=configuration['binding'])
        self.check()
        self.operator.delete_approval_sha256 = configuration['owner_approval_sha256']

    def check(self):
        action = self.approval.check()
        roster = self.operator.delete_principals
        require(isinstance(roster, dict) and 1 <= len(roster) <= 2
            and roster.get(self.operator.principal.owner_user_id) == self.operator.principal.channel_id)
        require(action['parameters'] == {'delete_completion': 'delete-completion-v1',
            'owner_approval_sha256': self.config['owner_approval_sha256'], 'delete_principals': roster})
        require(self.operator.expires_at_ms <= action['expires_at_ms'])
        require(time.time_ns() // 1_000_000 < self.operator.expires_at_ms)
        return action

    def native(self, *, intent_id=None):
        self.check()
        require(set(self.operator.store.signing_keys) == {'native'})
        # Native transport/credentials exist only in this native authority process.
        cfg = self.config['native']
        client = Client(cfg['origin'], load_token('', cfg['token_file']))
        bench = DeleteBench(self.config['bench_prefix'], kwargs_format=self.config['bench_kwargs_format'])
        return self.operator.delete_native(read=lambda path, params: client.request('GET', path, params=params),
            cleanup=lambda **kwargs: bench.call('purge_delete_vaults', **kwargs), intent_id=intent_id)

    def generation_ended(self, binding):
        records = [row for row in Journal(self.config['gateway_journal']).read()
            if row.get('run_id') == self.operator.run_id and row.get('binding') == binding]
        starts = [row for row in records if row['event'] == 'transport-start']
        terminals = [row for row in records if row['event'] in {'transport-completed', 'transport-failed'}]
        identities = [(row.get('request_id'), row.get('http_request_id'), row.get('action_id')) for row in starts]
        if (not starts or len(terminals) != len(starts)
            or any(not all(isinstance(value, str) and value for value in identity) for identity in identities)
            or len(set(identities)) != len(identities)):
            return False
        for start in starts:
            ends = [row for row in terminals if all(row.get(key) == start.get(key)
                for key in ('request_id', 'http_request_id', 'action_id', 'started_at_ms'))]
            if len(ends) != 1:
                return False
            end = ends[0]
            if not (type(start.get('started_at_ms')) is int and type(end.get('completed_at_ms')) is int
                and start['started_at_ms'] <= end['completed_at_ms'] <= time.time_ns() // 1_000_000
                and (end['event'] == 'transport-completed' and end.get('status') == 200 and bool(end.get('execution_id'))
                     or end['event'] == 'transport-failed' and end.get('fault_injected') is True and end.get('socket_attempted') is False)):
                return False
        return True

    def vectors(self, scope):
        proof = vector_evidence(scope.model_dump(mode='json'))
        # Parser spill files belong to the same File cleanup. Observe only;
        # the normal writer sweep owns erasure. Dangling symlinks count too.
        roots = [Path(self.config[key]) for key in ('delete_sandbox_input_root', 'delete_sandbox_output_root')]
        require(all(root.is_absolute() and root.is_dir() and not root.is_symlink() for root in roots))
        for row in proof['resources']:
            for job in row['index_jobs']:
                identity = str(UUID(job['job_id']))
                for root, extension in zip(roots, ('.pdf', '.json'), strict=True):
                    try:
                        (root / (identity + extension)).lstat()
                    except FileNotFoundError:
                        continue
                    raise ContractRefusal(ErrorCode.UNAVAILABLE)
        return proof

    def writer(self, *, intent_id=None):
        self.check()
        require(set(self.operator.store.signing_keys) == {'writer'})
        paths = list(self.operator.store.root.glob('*.json'))
        require(len(paths) <= 10000)
        frames = [json.loads(private_bytes(path))['observation'] for path in paths]
        frames = [frame for frame in frames if frame['kind'] == 'delete_native'
            and frame['release_commit'] == self.operator.store.release_commit
            and frame['selectors'].get('run_id') == self.operator.run_id
            and frame['site'] == self.operator.principal.site
            and (intent_id is None or frame['payload'].get('intent_id') == intent_id)]
        if intent_id is not None:
            if len(frames) != 1:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
        sessions = create_session_factory()
        completed, pending = 0, 0
        try:
            for frame in frames:
                self.check()
                try:
                    value = self.operator.delete_writer(selectors=frame['selectors'], sessions=sessions,
                        evidence=self.vectors,
                        generation_ended=self.generation_ended, intent_id=intent_id)
                    completed += 1
                except (ContractRefusal, RetrievalRefused):
                    if intent_id is not None:
                        raise
                    pending += 1
            return {'run_id': self.operator.run_id, 'completed': completed, 'pending': pending,
                **({'intent_id': value['intent_id'], 'writer_receipt_id': value['writer_receipt_id']} if intent_id is not None else {})}
        finally:
            sessions.kw['bind'].dispose()


def main():
    def terminate(_signum, _frame):
        raise AdapterRefused()
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('--operation', required=True, choices=['record', 'complete-recording', 'network', 'modal', 'fault', 'restart', 'hygiene', 'purge', 'bind-file', 'delete-native', 'delete-writer'])
    parser.add_argument('--watch', action='store_true', help='Poll the two DELETE producers only, until signed expiry')
    parser.add_argument('--input')
    args = parser.parse_args()
    try:
        config = json.loads(private_bytes(args.config))
        operator = configured_operator(config)
        if args.operation in {'delete-native', 'delete-writer'}:
            adapter = DeleteRuntime(operator, config, args.action)
            interval = config.get('delete_poll_seconds', 0.5)
            require(type(interval) in (int, float) and 0.25 <= interval <= 5)
            while True:
                result = adapter.native() if args.operation == 'delete-native' else adapter.writer()
                if not args.watch:
                    print(json.dumps(result))
                    return 0
                time.sleep(interval)
        require(not args.watch)
        adapter = DeploymentAdapters(operator, config, args.action)
        data = json.loads(private_bytes(args.input)) if args.input else {}
        if args.operation in {'modal', 'network', 'hygiene', 'bind-file', 'fault', 'complete-recording'}:
            result = {'modal': adapter.modal, 'network': adapter.network, 'hygiene': adapter.hygiene, 'bind-file': adapter.bind_file,
                'fault': adapter.fault, 'complete-recording': adapter.complete_recording}[args.operation](data)
        else:
            result = {'record': adapter.record, 'restart': adapter.restart, 'purge': adapter.purge}[args.operation]()
        # Hygiene inputs include raw nonces/identities, but results are already
        # minimized by OperatorRun. Never print the input or private config.
        print(json.dumps(result))
    except CompletionRefused as exc:
        print(json.dumps(failure_envelope(exc)))
        return 1
    except InstallRefused as exc:
        print(json.dumps({'state': 'refused', 'reason': exc.reason, 'retryable': False}))
        return 1
    except Exception:  # noqa: BLE001 -- operator boundary must suppress provider/SQL/command diagnostics
        print('acceptance_adapter_refused', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
