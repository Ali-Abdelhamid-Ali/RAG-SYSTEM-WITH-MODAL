"""Offline commissioning smoke with real adapter code and synthetic sources.

Never reads production configuration, contacts providers or changes services.
Temporary keys/records are deleted in finally. A dry-run cannot accept a release.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contracts.assistant_v2.models import Binding, TupleFilter
from contracts.assistant_v2.rules import canonical_json
from scr.exchange.collector_store import AUTHORITIES, CollectorStore
from scr.exchange.evidence import capabilities
from scr.exchange.observations import HOOKS
from scr.gpu_modal.gateway.acceptance import DOMAIN, GatewayAcceptance, Journal, now_ms, require
from tools.acceptance_v2.deploy.controllers import Approval, Bench, FaultController, ProcessController, PurgeController, guarded_main
from tools.acceptance_v2.deploy.kwargs_contract import JSON, PYTHON_LITERAL, decode
from tools.acceptance_v2.deploy.native_approval_relay import bench_tail
from tools.acceptance_v2.deploy.relays import TRANSPORTS
from tools.acceptance_v2.deploy.runtime import DeleteBench
from tools.acceptance_v2.deploy.sources import COMPONENTS, GatewayNetwork, ModalAdapter, NineComponentSampler
from tools.acceptance_v2.operator_collectors import OperatorRun

BINDING = {'site': 'university.test', 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a',
    'source_id': 'source-a', 'source_revision': 1, 'job_id': 'job-a'}


def smoke_transports():
    """Offline commissioning smoke: real sender and receivers, synthetic data."""
    nested = {'verified': True, 'pending': False, 'absent': None, 'rows': [{'labels': ['عربي', True, None]}]}
    payload = {'run_id': 'a' * 32, 'file_id': 'synthetic-file', 'pdf_sha256': 'b' * 64,
        'resource': {'site': 'university.test', 'probe': nested}}
    action = {'operation': 'install', 'parameters': {'pdf_sha256': payload['pdf_sha256'], 'lesson': 'lesson-a'}}
    config = {'run_id': payload['run_id'], 'site': 'university.test', 'lesson': 'lesson-a'}
    results = {}
    for transport, contract in TRANSPORTS.items():
        def invoke(argv, contract=contract):
            if contract == JSON:
                argv = bench_tail(argv, action=action, config=config)
            return json.dumps(decode(argv[-1], contract=PYTHON_LITERAL)).encode()
        adapter = DeleteBench if transport == 'delete-bench-execute' else Bench
        result = adapter([], kwargs_format=contract, invoke=invoke).call('bind_resource', **payload)
        if result != payload:
            raise RuntimeError('kwargs_round_trip_failed')
        results[transport] = True
    return results


def write(path, value):
    path.write_bytes(value if isinstance(value, bytes) else canonical_json(value))
    path.chmod(0o600)
    return str(path)


def dry_run(root):
    key = Ed25519PrivateKey.generate()
    public_file = write(root / 'operator-public', base64.b64encode(key.public_key().public_bytes_raw()))
    for directory in ('actions', 'state', 'journal', 'observations'):
        (root / directory).mkdir(mode=0o700)
    gateway_file = write(root / 'gateway.json', {'public_key_file': public_file,
        'actions_directory': str(root / 'actions'), 'state_directory': str(root / 'state'), 'journal_directory': str(root / 'journal')})
    run_id, release = 'a' * 32, 'b' * 40
    store = CollectorStore.for_operator(root / 'observations',
        {role: Ed25519PrivateKey.generate().private_bytes_raw() for role in set(AUTHORITIES.values())},
        release_commit=release, commissioned_hooks=HOOKS)
    principal = SimpleNamespace(site=BINDING['site'], owner_user_id=BINDING['owner_pseudonym'], channel_id=BINDING['channel_id'])
    operator = OperatorRun(run_id=run_id, approved_bindings=[BINDING], store=store, principal=principal, expires_at_ms=now_ms() + 60000)

    def approve(operation, parameters=None):
        value = {'schema': 'acceptance-deployment-action-v1', 'run_id': run_id, 'operation': operation,
            'action_id': os.urandom(16).hex(), 'starts_at_ms': now_ms() - 10000, 'expires_at_ms': now_ms() + 60000,
            'binding': BINDING, 'parameters': parameters or {}}
        item = {'action': value, 'signature': base64.b64encode(key.sign(DOMAIN + canonical_json(value))).decode()}
        path = write(root / (operation + '.json'), item)
        return Approval(path, public_file, operation=operation, run_id=run_id, binding=BINDING)

    gateway = GatewayAcceptance(gateway_file)
    def read(*_args):
        return {'message': {'binding': BINDING, 'status_evidence': {'events': [{'payload': {'answer_id': None, 'card_id': None}}]}}}
    fault = FaultController(gateway_file, approve('failure'), read)
    attempted = []

    async def send_fault():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: attempted.append(req) or httpx.Response(200))) as client:
            envelope = SimpleNamespace(manifest=SimpleNamespace(binding=Binding.model_validate(BINDING)), request_id='request-fault')
            try:
                await gateway.send(client, client.build_request('POST', 'https://approved.modal.run/v1/chat/completions'),
                    envelope=envelope, http_request_id='http-fault')
            except httpx.ConnectError:
                return
            require(False)

    with operator.modal_fault(BINDING, arm=fault.arm, restore=fault.restore, inspect_fault=fault.inspect_fault):
        asyncio.run(send_fault())
    require(not attempted and operator.last_fault['transport_failures'] == 1)
    operator.failure(binding=BINDING, dispatches=[{'binding': BINDING, 'upstream_attempted': True, 'outcome': 'failed',
        'fallback_requests': 0, 'general_fallback_requests': 0, 'plaintext_logged': False}], native_status='refused', status_evidence={})

    approval = approve('modal_execution')
    stamp = now_ms()
    deployment = {'workspace': 'university', 'compute_region': 'eu-west', 'routing_region': 'eu-west', 'deployment_id': 'prod'}
    metadata = {'request_id': 'request-a', 'http_request_id': 'http-a', 'execution_id': 'execution-a', 'deployment': deployment}
    gateway.journal.append({'event': 'transport-completed', 'run_id': run_id, 'binding': BINDING,
        'request_id': metadata['request_id'], 'execution_id': metadata['execution_id'], 'destination': 'approved.modal.run',
        'port': 443, 'socket_attempted': True, 'fault_injected': False, 'status': 200, 'started_at_ms': stamp - 10, 'completed_at_ms': stamp})
    GatewayNetwork(root / 'journal').collect(operator=operator, approval=approval, gateway=metadata,
        approved_url='https://approved.modal.run', deployment_id='prod', started_at_ms=stamp - 1000, finished_at_ms=stamp + 1)
    receipt = {'schema': 'university-generation-execution-v1', **metadata, 'started_at_ms': stamp - 10, 'completed_at_ms': stamp}
    entry = SimpleNamespace(message=json.dumps(receipt), object_id='fu-approved', context_ids=['ta-synthetic'],
        timestamp=datetime.fromtimestamp((stamp + 1) / 1000, UTC))
    info = SimpleNamespace(server_url='https://approved.modal.run', unauthenticated=False,
        image_info=SimpleNamespace(image_id='im-approved', image_name=None), routing_region='eu-west', compute_regions=['eu-west'])

    @contextmanager
    def server(_config):
        yield SimpleNamespace(info=lambda **_kw: info, object_id='fu-approved', logs=SimpleNamespace(fetch=lambda **_kw: [entry]))

    ModalAdapter({'workspace': 'university', 'approved_server_id': 'fu-approved', 'approved_url': info.server_url,
        'approved_image_ref': '', 'approved_image_id': 'im-approved', 'deployment': deployment}, server_factory=server).collect(
        operator=operator, approval=approval, gateway=metadata, started_at_ms=stamp - 1000, finished_at_ms=stamp + 1)

    current = [0]
    def process_read(*_args):
        return {'message': {'binding': BINDING, 'instance': 'worker-' + str(current[0]), 'sequence': 1, 'cursor': 1, 'durable_snapshot': {'sequence': 1}}}
    def invoke(argv):
        if argv[1] == 'restart':
            current[0] += 1
    process = ProcessController(approval=approve('lifecycle'), bench=SimpleNamespace(call=lambda *_a, **_kw: None), read=process_read,
        restart_command=['/usr/bin/systemctl', 'restart', 'acceptance-canary-test.service'],
        ensure_command=['/usr/bin/systemctl', 'start', 'acceptance-canary-test.service'], journal=Journal(root / 'journal'),
        state_directory=root / 'state', invoke=invoke)
    observed = operator.restart(BINDING, snapshot=process.snapshot, restart=process.restart, reconnect=process.reconnect)
    require(observed['instance_before'] != observed['instance_after'])

    stamp = now_ms()
    def samples(argv):
        return canonical_json({'run_id': run_id, 'component': argv[0], 'started_at_ms': stamp - 1000,
            'finished_at_ms': stamp, 'complete': True, 'records': ['synthetic-runtime-event']})
    NineComponentSampler({c: [c, '{start_ms}', '{end_ms}'] for c in COMPONENTS}, invoke=samples).collect(
        operator=operator, approval=approve('hygiene'), canaries=['nonce-a', 'nonce-b', 'identity-a', 'identity-b'],
        started_at_ms=stamp - 1000, finished_at_ms=stamp, flow_window={'run_id': run_id, 'started_at_ms': stamp - 1000,
            'finished_at_ms': stamp, 'complete': True, 'backend_to_frappe_connections': 0},
        error_window={'run_id': run_id, 'started_at_ms': stamp - 1000, 'finished_at_ms': stamp})

    resource = {'kind': 'academic', 'site': BINDING['site'], 'resource_id': 'resource-a', 'resource_version': 1,
        'course_id': 'course-a', 'lesson_id': 'lesson-a', 'placement_id': 'placement-a', 'semester_id': 'semester-a'}
    proof = {'readback_verified': True, 'vector_count': 0, 'resources': [{'state': 'purged', 'writer_fenced': True,
        'producers_drained': True, 'text_count': 0, 'encrypted_chunk_count': 0,
        'tombstone': {'journal_digest': 'd' * 64}, 'versions': [{'fence': 'fence-a'}]}]}
    purge = PurgeController(approval=approve('purge', {'resource': resource}),
        bench=SimpleNamespace(call=lambda *_a, **_kw: None),
        native=lambda *_a: {'message': {'run_id': run_id, 'resource': resource, 'vault_count': 0}},
        writer=SimpleNamespace(evidence=lambda **_kw: proof), journal=Journal(root / 'journal'), state_directory=root / 'state')
    purge.collect(operator, TupleFilter(site=BINDING['site'], owner_pseudonym=BINDING['owner_pseudonym'], any_of=[resource]))

    public = write(root / 'observer-public.json', {role: base64.b64encode(key).decode() for role, key in store.keys.items()})
    config = write(root / 'collectors.json', {'directory': str(store.root), 'observer_public_key_file': public,
        'release_commit': release, 'commissioned_hooks': list(HOOKS)})
    old = {key: os.environ.get(key) for key in ('ASSISTANT_ACCEPTANCE_COLLECTORS_FILE', 'ASSISTANT_RELEASE_COMMIT')}
    try:
        os.environ.update(ASSISTANT_ACCEPTANCE_COLLECTORS_FILE=config, ASSISTANT_RELEASE_COMMIT=release)
        actual = capabilities()
        require(set(HOOKS).issubset(actual['hooks']) and actual['operator_required'] == [])
        return {'mode': 'fixture', 'production_accepted': False, 'commissioned_hooks': list(HOOKS), 'capabilities': actual,
            'transport_smokes': smoke_transports(),
            'adapter_smokes': dict.fromkeys(('modal_execution', 'failure', 'lifecycle', 'hygiene', 'purge'), True)}
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true', required=True)
    parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='acceptance-commission-') as directory:
        print(json.dumps(dry_run(Path(directory))))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
